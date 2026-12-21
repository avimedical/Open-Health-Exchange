import logging
import secrets
from html import escape
from urllib.parse import urlencode

from django.conf import settings
from django.core import signing
from django.core.cache import cache
from django.http import HttpResponse, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views import View
from rest_framework import status, viewsets
from rest_framework.decorators import action, api_view, permission_classes
from rest_framework.exceptions import PermissionDenied
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.throttling import AnonRateThrottle, UserRateThrottle

from base.models import EHRUser, Provider, ProviderLink
from base.serializers import (
    DeviceSyncRequestSerializer,
    DeviceSyncResultSerializer,
    HealthDataCapabilitiesSerializer,
    ProviderLinkSerializer,
    ProviderSerializer,
)

logger = logging.getLogger(__name__)

SUPPORTED_LINK_PROVIDERS = ["withings", "fitbit"]
LINK_TOKEN_SALT = "base.provider-link"
LINK_TOKEN_MAX_AGE = 600  # seconds


def _caller_ehr_user_id(request, claimed: str | None) -> str:
    """The patient is the authenticated user: an ehr_user_id sent with the request must be their own."""
    own: str = request.user.ehr_user_id
    if claimed and claimed != own:
        raise PermissionDenied("ehr_user_id does not belong to the authenticated user")
    return own


def _deeplink_redirect(url: str) -> HttpResponse:
    """
    Create an HTML response that redirects to a custom URL scheme (deeplink).
    Django's HttpResponseRedirect blocks non-http(s) schemes for security,
    so we use an HTML page with JavaScript and meta refresh fallback.
    """
    escaped_url = escape(url)
    html = f"""<!DOCTYPE html>
<html>
<head>
    <meta charset="utf-8">
    <meta http-equiv="refresh" content="0;url={escaped_url}">
    <title>Redirecting...</title>
</head>
<body>
    <p>Redirecting to app...</p>
    <script>window.location.href = "{escaped_url}";</script>
</body>
</html>"""
    return HttpResponse(html, content_type="text/html")


class ProviderViewSet(viewsets.ReadOnlyModelViewSet):
    """
    ViewSet for viewing health data providers.
    Provides list and detail views for available providers.
    """

    queryset = Provider.objects.filter(active=True)
    serializer_class = ProviderSerializer
    permission_classes = [AllowAny]  # Public information
    throttle_classes = [UserRateThrottle, AnonRateThrottle]

    @action(detail=False, methods=["get"])
    def capabilities(self, request):
        """Get health data capabilities and supported features"""
        capabilities_data = {
            "supported_providers": ["withings", "fitbit"],
            "supported_data_types": ["heart_rate", "steps", "rr_intervals", "ecg", "blood_pressure", "weight"],
            "webhook_endpoints": {"withings": "/webhooks/withings/", "fitbit": "/webhooks/fitbit/"},
            "sync_frequencies": {
                "real_time": "Webhook-triggered (immediate)",
                "daily": "Daily at 06:00 UTC",
                "weekly": "Weekly on Sundays at 06:00 UTC",
            },
        }
        serializer = HealthDataCapabilitiesSerializer(capabilities_data)
        return Response(serializer.data)


class HealthSyncViewSet(viewsets.ViewSet):
    """
    ViewSet for health data synchronization operations.
    Provides status checking and sync management.
    """

    permission_classes = [IsAuthenticated]
    throttle_classes = [UserRateThrottle, AnonRateThrottle]

    @action(detail=False, methods=["get"])
    def status(self, request):
        """Get synchronization status for a user and provider"""
        ehr_user_id = _caller_ehr_user_id(request, request.query_params.get("ehr_user_id"))
        provider = request.query_params.get("provider")

        try:
            user = EHRUser.objects.get(ehr_user_id=ehr_user_id)
        except EHRUser.DoesNotExist:
            return Response({"error": f"User {ehr_user_id} not found"}, status=status.HTTP_404_NOT_FOUND)

        def get_provider_sync_status(user_obj: EHRUser, prov: str) -> dict:
            """Extract sync status from ProviderLink.extra_data"""
            try:
                provider_link = ProviderLink.objects.filter(user=user_obj, provider__provider_type=prov).first()

                if not provider_link or not provider_link.extra_data:
                    return {
                        "status": "no_recent_sync",
                        "last_sync": None,
                        "records_synced": None,
                        "errors": [],
                    }

                extra = provider_link.extra_data

                # Check for health data sync info
                last_sync = extra.get("last_health_data_sync")
                if last_sync:
                    sync_success = extra.get("last_health_sync_success", False)
                    records_synced = extra.get("last_health_sync_fhir_resources_created", 0)
                    error_count = extra.get("last_health_sync_errors", 0)

                    return {
                        "status": "completed" if sync_success else "failed",
                        "last_sync": last_sync,
                        "records_synced": records_synced,
                        "errors": [] if error_count == 0 else [f"{error_count} error(s) during sync"],
                    }

                # Fallback: check device sync info
                last_device_sync = extra.get("last_device_sync")
                if last_device_sync:
                    return {
                        "status": "completed",
                        "last_sync": last_device_sync,
                        "records_synced": extra.get("last_sync_device_count", 0),
                        "errors": [],
                    }

                return {
                    "status": "no_recent_sync",
                    "last_sync": None,
                    "records_synced": None,
                    "errors": [],
                }

            except Exception as e:
                logger.warning(f"Error getting sync status for {prov}: {e}")
                return {
                    "status": "no_recent_sync",
                    "last_sync": None,
                    "records_synced": None,
                    "errors": [],
                }

        if provider:
            # Get status for specific provider
            sync_status = get_provider_sync_status(user, provider)
            status_data = {"ehr_user_id": ehr_user_id, "provider": provider, **sync_status}
        else:
            # Get status for all providers
            providers = ["withings", "fitbit"]
            all_statuses = {}

            for prov in providers:
                all_statuses[prov] = get_provider_sync_status(user, prov)

            status_data = {"ehr_user_id": ehr_user_id, "providers": all_statuses}

        return Response(status_data)

    @action(detail=False, methods=["get"])
    def providers(self, request):
        """Get connected providers for a user"""
        ehr_user_id = _caller_ehr_user_id(request, request.query_params.get("ehr_user_id"))

        try:
            user = EHRUser.objects.get(ehr_user_id=ehr_user_id)
        except EHRUser.DoesNotExist:
            return Response({"error": f"User {ehr_user_id} not found"}, status=status.HTTP_404_NOT_FOUND)

        # Get provider links
        provider_links = ProviderLink.objects.filter(user=user)
        serializer = ProviderLinkSerializer(provider_links, many=True)

        return Response(
            {"ehr_user_id": ehr_user_id, "connected_providers": serializer.data, "total_providers": len(provider_links)}
        )

    @action(detail=False, methods=["get"])
    def devices(self, request):
        """
        Get devices for a user from FHIR.

        OHE has system-level FHIR access, so it can fetch Device resources
        that the patient app cannot access directly due to Patient Compartment restrictions.

        Query params:
            ehr_user_id: Optional. Must be the authenticated user's own EHR ID.
            provider: Optional. Filter by provider (withings, fitbit).
        """
        ehr_user_id = _caller_ehr_user_id(request, request.query_params.get("ehr_user_id"))
        provider = request.query_params.get("provider")

        logger.info(f"[devices] Request received - ehr_user_id: {ehr_user_id}, provider: {provider}")

        try:
            user = EHRUser.objects.get(ehr_user_id=ehr_user_id)
            logger.info(f"[devices] Found user: {user.username}")
        except EHRUser.DoesNotExist:
            logger.warning(f"[devices] User not found: {ehr_user_id}")
            return Response({"error": f"User {ehr_user_id} not found"}, status=status.HTTP_404_NOT_FOUND)

        try:
            from publishers.fhir.device_publisher import DevicePublisher

            device_publisher = DevicePublisher()
            patient_reference = f"Patient/{ehr_user_id}"

            logger.info(f"[devices] Querying FHIR for devices - patient_reference: {patient_reference}")

            if provider:
                # Get devices for specific provider
                logger.info(f"[devices] Fetching devices for provider: {provider}")
                devices = device_publisher.find_devices_by_provider(provider, patient_reference)
                logger.info(f"[devices] Found {len(devices)} devices for provider {provider}")
            else:
                # Get devices for all providers
                devices = []
                for prov in ["withings", "fitbit"]:
                    try:
                        logger.info(f"[devices] Fetching devices for provider: {prov}")
                        prov_devices = device_publisher.find_devices_by_provider(prov, patient_reference)
                        logger.info(f"[devices] Found {len(prov_devices)} devices for provider {prov}")
                        devices.extend(prov_devices)
                    except Exception as e:
                        logger.warning(f"[devices] Error fetching {prov} devices: {e}")

            # Transform to simplified response format
            device_list = []
            for device in devices:
                device_info = {
                    "id": device.get("id"),
                    "manufacturer": device.get("manufacturer"),
                    "model": device.get("name") or device.get("displayName"),
                    "status": device.get("status"),
                    "type": None,
                    "last_updated": device.get("meta", {}).get("lastUpdated"),
                }

                # Extract device type
                device_types = device.get("type", [])
                if device_types:
                    device_info["type"] = device_types[0].get("text")

                # Extract provider from identifiers
                for identifier in device.get("identifier", []):
                    system = identifier.get("system", "")
                    if "withings.com" in system:
                        device_info["provider"] = "withings"
                        device_info["provider_device_id"] = identifier.get("value")
                    elif "fitbit.com" in system:
                        device_info["provider"] = "fitbit"
                        device_info["provider_device_id"] = identifier.get("value")

                device_list.append(device_info)

            # Deduplicate by provider_device_id, keeping only the latest entry for each physical device
            logger.info(f"[devices] Before deduplication: {len(device_list)} devices")
            deduplicated_devices: dict[str, dict] = {}
            for device_info in device_list:
                provider_device_id = device_info.get("provider_device_id")
                if not provider_device_id:
                    # Keep devices without provider_device_id (shouldn't happen, but be safe)
                    deduplicated_devices[device_info.get("id", "")] = device_info
                    continue

                existing = deduplicated_devices.get(provider_device_id)
                if not existing:
                    deduplicated_devices[provider_device_id] = device_info
                else:
                    # Compare last_updated timestamps, keep the newer one
                    existing_ts = existing.get("last_updated") or ""
                    current_ts = device_info.get("last_updated") or ""
                    if current_ts > existing_ts:
                        deduplicated_devices[provider_device_id] = device_info

            device_list = list(deduplicated_devices.values())
            logger.info(f"[devices] After deduplication: {len(device_list)} unique devices")

            logger.info(f"[devices] Returning {len(device_list)} devices for user {ehr_user_id}")

            return Response(
                {
                    "ehr_user_id": ehr_user_id,
                    "devices": device_list,
                    "total_devices": len(device_list),
                    "provider_filter": provider,
                }
            )

        except Exception as e:
            logger.error(f"[devices] Error fetching devices for user {ehr_user_id}: {e}", exc_info=True)
            return Response(
                {"error": "Failed to fetch devices", "message": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )

    @action(detail=False, methods=["post"])
    def trigger_device_sync(self, request):
        """Trigger device synchronization (for testing/admin use)"""
        serializer = DeviceSyncRequestSerializer(data=request.data)
        if not serializer.is_valid():
            return Response(serializer.errors, status=status.HTTP_400_BAD_REQUEST)

        ehr_user_id = _caller_ehr_user_id(request, serializer.validated_data.get("ehr_user_id"))
        provider = serializer.validated_data["provider"]

        try:
            user = EHRUser.objects.get(ehr_user_id=ehr_user_id)
        except EHRUser.DoesNotExist:
            return Response({"error": f"User {ehr_user_id} not found"}, status=status.HTTP_404_NOT_FOUND)

        # Check provider connection
        provider_link = ProviderLink.objects.filter(
            user=user, provider__provider_type=provider, provider__active=True
        ).first()

        if not provider_link:
            return Response(
                {"error": f"No active {provider} connection found for user {ehr_user_id}"},
                status=status.HTTP_404_NOT_FOUND,
            )

        # Queue device sync task (would use Huey in production)
        from ingestors.device_sync_service import MockDeviceSyncService

        device_sync_service = MockDeviceSyncService()

        try:
            result = device_sync_service.sync_user_devices(ehr_user_id, provider)

            # Cache result
            cache_key = f"device_sync_status:{ehr_user_id}:{provider}"
            cache.set(
                cache_key,
                {
                    "status": "completed" if result.success else "failed",
                    "timestamp": timezone.now().isoformat(),
                    "devices_processed": result.processed_devices,
                    "associations_created": result.processed_associations,
                    "errors": result.errors,
                },
                timeout=settings.HUEY_TASK_CONFIG["DEFAULT_TIMEOUT"],
            )

            response_data = {
                "message": "Device sync completed",
                "sync_id": f"device-sync-{timezone.now().strftime('%Y%m%d-%H%M%S')}",
                "ehr_user_id": ehr_user_id,
                "provider": provider,
                "devices_processed": result.processed_devices,
                "associations_created": result.processed_associations,
                "success": result.success,
                "errors": result.errors[:3] if result.errors else [],
            }

            response_serializer = DeviceSyncResultSerializer(response_data)
            return Response(response_serializer.data)

        except Exception as e:
            logger.error(f"Device sync error: {e}")
            return Response(
                {"error": "Device sync failed", "message": str(e)}, status=status.HTTP_500_INTERNAL_SERVER_ERROR
            )


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def create_provider_link(request, provider):
    """
    Return a single-use path that starts the provider OAuth flow for the authenticated user.

    The app opens the path in the browser, which carries no bearer token: the signed link token
    names the user instead. Body (optional): success_url, error_url (mobile deeplinks).
    """
    if provider not in SUPPORTED_LINK_PROVIDERS:
        return Response(
            {"error": f"Unsupported provider: {provider}", "supported_providers": SUPPORTED_LINK_PROVIDERS},
            status=status.HTTP_400_BAD_REQUEST,
        )

    ehr_user_id = _caller_ehr_user_id(request, request.data.get("ehr_user_id"))
    claims = {"u": ehr_user_id, "p": provider, "n": secrets.token_urlsafe(16)}
    for key, field in (("s", "success_url"), ("e", "error_url")):
        if value := request.data.get(field):
            claims[key] = value

    link_token = signing.dumps(claims, salt=LINK_TOKEN_SALT)
    path = f"{reverse('initiate-provider-linking', args=[provider])}?{urlencode({'link_token': link_token})}"
    return Response({"path": path, "expires_in": LINK_TOKEN_MAX_AGE})


class InitiateProviderLinkingView(View):
    """
    View to initiate provider linking with proper user context.
    Stores the EHR user ID in session before redirecting to OAuth flow.
    """

    def get(self, request, provider):
        """
        Initiate provider linking for the user a link token or the request's authentication names.

        Expected usage:
        - From the app: the path create_provider_link returns, /api/base/link/{provider}/?link_token=...
        - Via authenticated request: /api/base/link/{provider}/ (uses current user)
        """
        if provider not in SUPPORTED_LINK_PROVIDERS:
            return JsonResponse(
                {"error": f"Unsupported provider: {provider}", "supported_providers": SUPPORTED_LINK_PROVIDERS},
                status=400,
            )

        link_token = request.GET.get("link_token")
        if link_token:
            try:
                claims = signing.loads(link_token, salt=LINK_TOKEN_SALT, max_age=LINK_TOKEN_MAX_AGE)
            except signing.BadSignature:
                return JsonResponse({"error": "Invalid or expired link token"}, status=403)
            if claims.get("p") != provider:
                return JsonResponse({"error": "Link token was issued for another provider"}, status=403)
            if not cache.add(f"provider-link-token:{claims['n']}", True, LINK_TOKEN_MAX_AGE):
                return JsonResponse({"error": "Link token was already used"}, status=403)
            ehr_user_id = claims["u"]
            success_url = claims.get("s")
            error_url = claims.get("e")
        else:
            ehr_user_id = self._authenticated_ehr_user_id(request)
            if not ehr_user_id:
                return JsonResponse(
                    {
                        "error": "Authentication required",
                        "message": f"Start linking with POST /api/base/link/{provider}/start/",
                    },
                    status=401,
                )
            claimed = request.GET.get("ehr_user_id")
            if claimed and claimed != ehr_user_id:
                return JsonResponse({"error": "ehr_user_id does not belong to the authenticated user"}, status=403)
            success_url = request.GET.get("success_url")
            error_url = request.GET.get("error_url")

        # Validate that the EHR user exists
        try:
            from base.models import EHRUser

            EHRUser.objects.get(ehr_user_id=ehr_user_id)
        except EHRUser.DoesNotExist:
            return JsonResponse({"error": f"EHR user {ehr_user_id} not found"}, status=404)

        # If not provided by the link token or query params, check provider configuration
        if not success_url or not error_url:
            try:
                provider_obj = Provider.objects.get(provider_type=provider, active=True)
                success_url = success_url or provider_obj.success_deeplink_url
                error_url = error_url or provider_obj.error_deeplink_url
            except Provider.DoesNotExist:
                logger.warning(f"Provider {provider} not found in database")

        # Store user context in session for the OAuth flow
        request.session["linking_ehr_user_id"] = ehr_user_id
        request.session["linking_provider"] = provider
        request.session["linking_timestamp"] = timezone.now().isoformat()

        # Store custom deeplink URLs if provided
        if success_url:
            request.session["linking_success_url"] = success_url
            logger.info(f"Using custom success URL: {success_url}")

        if error_url:
            request.session["linking_error_url"] = error_url
            logger.info(f"Using custom error URL: {error_url}")

        request.session.save()

        logger.info(f"Initiating {provider} OAuth linking for EHR user {ehr_user_id}")

        # Redirect to social auth URL
        social_auth_url = reverse("social:begin", args=[provider])
        return redirect(social_auth_url)

    @staticmethod
    def _authenticated_ehr_user_id(request) -> str | None:
        """The EHR user of the session (web) or of a bearer token (JWT-based requests)."""
        if request.user.is_authenticated:
            return getattr(request.user, "ehr_user_id", None)

        auth_header = request.META.get("HTTP_AUTHORIZATION", "")
        if auth_header.startswith("Bearer "):
            try:
                from mozilla_django_oidc.contrib.drf import get_oidc_backend

                token = auth_header.split(" ")[1]
                user = get_oidc_backend().get_or_create_user(token, None, None)
                if user and hasattr(user, "ehr_user_id"):
                    ehr_user_id: str = user.ehr_user_id
                    return ehr_user_id
            except Exception as e:
                logger.warning(f"Could not extract user from bearer token: {e}")
        return None


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def provider_linking_status(request, provider):
    """
    Check the status of provider linking for the authenticated user.
    Returns information about existing provider links.
    """
    ehr_user_id = _caller_ehr_user_id(request, request.GET.get("ehr_user_id"))

    try:
        from base.models import EHRUser, ProviderLink

        target_user = EHRUser.objects.get(ehr_user_id=ehr_user_id)

        # Check for existing provider links
        provider_links = ProviderLink.objects.filter(user=target_user, provider__provider_type=provider)

        links_data = [
            {
                "provider_name": link.provider.name,
                "provider_type": link.provider.provider_type,
                "external_user_id": link.external_user_id,
                "active": link.provider.active,
                "linked_at": link.linked_at.isoformat() if hasattr(link, "linked_at") and link.linked_at else None,
            }
            for link in provider_links
        ]

        return Response(
            {
                "ehr_user_id": ehr_user_id,
                "provider": provider,
                "linked": len(links_data) > 0,
                "links": links_data,
                "total_links": len(links_data),
            }
        )

    except EHRUser.DoesNotExist:
        return Response({"error": f"EHR user {ehr_user_id} not found"}, status=404)


class ProviderLinkSuccessView(View):
    """
    Success page shown after successful provider linking.
    Supports mobile app deeplinks for seamless integration.
    """

    def get(self, request):
        """
        Display success page or redirect to mobile app deeplink if configured.
        """
        # Get provider information from session (stored during OAuth flow)
        provider = request.session.get("linking_provider", "provider")
        ehr_user_id = request.session.get("linking_ehr_user_id")
        success_url = request.session.get("linking_success_url")

        # Clear the linking session data since we're done
        request.session.pop("linking_provider", None)
        request.session.pop("linking_ehr_user_id", None)
        request.session.pop("linking_timestamp", None)
        request.session.pop("linking_success_url", None)
        request.session.pop("linking_error_url", None)

        # If deeplink URL is configured, redirect to mobile app
        if success_url:
            from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

            # Parse the deeplink URL
            parsed = urlparse(success_url)

            # Add provider and user info as query parameters
            query_params = parse_qs(parsed.query)
            query_params["provider"] = [provider]
            if ehr_user_id:
                query_params["ehr_user_id"] = [ehr_user_id]
            query_params["status"] = ["success"]

            # Rebuild URL with updated query parameters
            new_query = urlencode(query_params, doseq=True)
            deeplink_url = urlunparse(
                (parsed.scheme, parsed.netloc, parsed.path, parsed.params, new_query, parsed.fragment)
            )

            logger.info(f"Redirecting to mobile app success deeplink: {deeplink_url}")
            return _deeplink_redirect(deeplink_url)

        # Otherwise, render the default success template
        return render(request, "base/provider_link_success.html", {"provider": provider})


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def trigger_device_sync(request, provider):
    """
    Manually trigger device synchronization for a provider.
    This will be used to test the device sync flow.
    """
    ehr_user_id = _caller_ehr_user_id(request, request.data.get("ehr_user_id") or request.GET.get("ehr_user_id"))

    try:
        from base.models import EHRUser, ProviderLink

        target_user = EHRUser.objects.get(ehr_user_id=ehr_user_id)

        # Find active provider link
        provider_link = ProviderLink.objects.filter(
            user=target_user, provider__provider_type=provider, provider__active=True
        ).first()

        if not provider_link:
            return Response({"error": f"No active {provider} provider link found for user {ehr_user_id}"}, status=404)

        # Queue device and health sync tasks in parallel
        try:
            # Get provider configuration
            from ingestors.constants import PROVIDER_CONFIGS, Provider

            try:
                provider_enum = Provider(provider)
                provider_config = PROVIDER_CONFIGS.get(provider_enum)
                if not provider_config:
                    return Response({"error": f"No configuration found for provider {provider}"}, status=400)
            except ValueError:
                return Response({"error": f"Unsupported provider: {provider}"}, status=400)

            # Get access token from provider link
            access_token = None
            if provider_link.extra_data and "access_token" in provider_link.extra_data:
                access_token = provider_link.extra_data["access_token"]

            if not access_token:
                return Response({"error": f"No access token found for {provider} provider link"}, status=400)

            # Get configured data types from database provider settings
            from base.models import Provider as ProviderModel

            try:
                provider_db = ProviderModel.objects.get(provider_type=provider, active=True)
                effective_data_types = provider_db.get_effective_data_types()
                webhook_enabled = provider_db.is_webhook_enabled()
            except ProviderModel.DoesNotExist:
                # Fallback to config defaults if provider not in database
                effective_data_types = provider_config.default_health_data_types
                webhook_enabled = provider_config.supports_webhooks
                logger.warning(f"Provider {provider} not found in database, using config defaults")

            from ingestors.health_data_tasks import sync_user_health_data_initial
            from ingestors.tasks import ensure_webhook_subscriptions, sync_user_devices

            # Queue device sync (high priority)
            sync_user_devices(target_user.ehr_user_id, provider)

            # Queue health data sync (low priority for initial sync)
            if effective_data_types:  # Only sync if data types are configured
                sync_user_health_data_initial(
                    target_user.ehr_user_id,
                    provider,
                    lookback_days=30,  # Initial sync covers last 30 days
                    data_types=effective_data_types,
                )

            # Queue webhook subscription creation (medium priority, async)
            if webhook_enabled and effective_data_types:
                ensure_webhook_subscriptions(target_user.ehr_user_id, provider, data_types=effective_data_types)
                logger.info(f"Queued webhook subscription creation for user {target_user.ehr_user_id}")
            else:
                logger.info(f"Webhooks disabled or no data types configured for {provider}")

        except Exception as e:
            logger.error(f"Error queuing device sync task: {e}")
            return Response({"error": f"Failed to queue device sync: {str(e)}"}, status=500)

        return Response(
            {
                "message": f"Device sync initiated for {provider}",
                "ehr_user_id": ehr_user_id,
                "provider": provider,
                "provider_link_id": provider_link.id,
            }
        )

    except EHRUser.DoesNotExist:
        return Response({"error": f"EHR user {ehr_user_id} not found"}, status=404)


@api_view(["POST", "DELETE"])
@permission_classes([IsAuthenticated])
def unlink_provider(request, provider):
    """
    Unlink a health provider from the authenticated user's account.

    This will:
    1. Delete the UserSocialAuth record (OAuth tokens)
    2. Automatically delete the ProviderLink (via signal handler)
    3. Provider webhooks will stop working for this user

    Accepts POST or DELETE methods for compatibility.
    """
    ehr_user_id = _caller_ehr_user_id(
        request, request.data.get("ehr_user_id") or request.query_params.get("ehr_user_id")
    )

    if provider not in SUPPORTED_LINK_PROVIDERS:
        return Response(
            {"error": f"Unsupported provider: {provider}", "supported_providers": SUPPORTED_LINK_PROVIDERS},
            status=status.HTTP_400_BAD_REQUEST,
        )

    try:
        user = EHRUser.objects.get(ehr_user_id=ehr_user_id)
    except EHRUser.DoesNotExist:
        return Response({"error": f"EHR user {ehr_user_id} not found"}, status=status.HTTP_404_NOT_FOUND)

    # Find and delete the UserSocialAuth record
    # The signal handler will automatically delete the ProviderLink
    from social_django.models import UserSocialAuth

    try:
        deleted_count, _ = UserSocialAuth.objects.filter(user=user, provider=provider).delete()
        if deleted_count == 0:
            raise UserSocialAuth.DoesNotExist

        logger.info(f"Successfully unlinked {provider} for user {ehr_user_id}")

        return Response(
            {
                "message": f"Successfully unlinked {provider}",
                "ehr_user_id": ehr_user_id,
                "provider": provider,
                "status": "unlinked",
            }
        )
    except UserSocialAuth.DoesNotExist:
        # Check if there's a ProviderLink without UserSocialAuth (edge case)
        orphan_link = ProviderLink.objects.filter(user=user, provider__provider_type=provider).first()
        if orphan_link:
            orphan_link.delete()
            logger.info(f"Deleted orphan ProviderLink for {provider} user {ehr_user_id}")
            return Response(
                {
                    "message": f"Successfully unlinked {provider} (cleaned up orphan link)",
                    "ehr_user_id": ehr_user_id,
                    "provider": provider,
                    "status": "unlinked",
                }
            )

        return Response(
            {"error": f"No {provider} connection found for user {ehr_user_id}"}, status=status.HTTP_404_NOT_FOUND
        )


class ProviderLinkErrorView(View):
    """
    Error page shown when provider linking fails.
    Supports mobile app deeplinks with error details.
    """

    def get(self, request):
        """
        Display error page or redirect to mobile app deeplink with error details.
        """
        # Get provider and error information from session/query params
        provider = request.session.get("linking_provider", "provider")
        ehr_user_id = request.session.get("linking_ehr_user_id")
        error_url = request.session.get("linking_error_url")

        # Get error details from query parameters (set by OAuth error handler)
        error_code = request.GET.get("error", "unknown_error")
        error_message = request.GET.get("error_description", "Provider linking failed")

        # If deeplink URL is configured, redirect to mobile app with error details
        if error_url:
            from urllib.parse import parse_qs, urlencode, urlparse, urlunparse

            # Parse the deeplink URL
            parsed = urlparse(error_url)

            # Add provider, user info, and error details as query parameters
            query_params = parse_qs(parsed.query)
            query_params["provider"] = [provider]
            if ehr_user_id:
                query_params["ehr_user_id"] = [ehr_user_id]
            query_params["status"] = ["error"]
            query_params["error"] = [error_code]
            query_params["message"] = [error_message]

            # Rebuild URL with updated query parameters
            new_query = urlencode(query_params, doseq=True)
            deeplink_url = urlunparse(
                (parsed.scheme, parsed.netloc, parsed.path, parsed.params, new_query, parsed.fragment)
            )

            logger.info(f"Redirecting to mobile app error deeplink: {deeplink_url}")

            # Clear session data after redirecting to error deeplink
            request.session.pop("linking_provider", None)
            request.session.pop("linking_ehr_user_id", None)
            request.session.pop("linking_timestamp", None)
            request.session.pop("linking_success_url", None)
            request.session.pop("linking_error_url", None)

            return _deeplink_redirect(deeplink_url)

        # Keep the session data for potential retry if no deeplink
        # Don't clear it like we do in success view

        # Render the error template
        return render(
            request,
            "base/provider_link_error.html",
            {"provider": provider, "error_code": error_code, "error_message": error_message},
        )
