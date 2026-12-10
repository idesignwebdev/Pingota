import base64
import json
from types import SimpleNamespace
from unittest import mock

from django.test import SimpleTestCase, TestCase, override_settings

from apps.network.mikrotik import RouterError, record_health
from apps.network.onboarding import install_script
from apps.network.tunguard import register_router, server_public_key
from apps.tenants.models import Isp, Router
from core.crypto import encrypt

TEST_KEY = "ZMD6DO1R8ZmXwA-qxTiemkgDNI3ZqSWbaSyoZWCSe5Q="


@override_settings(TUNGARD_API_URL="http://tunguard.test:9000", TUNGARD_API_KEY="test-api-key")
class TunGuardClientTests(SimpleTestCase):
    @override_settings(
        FIELD_ENCRYPTION_KEY=TEST_KEY,
        ROUTER_TUNNEL_HOST="vpn.pingota.example",
        ROUTER_TUNNEL_PORT=13231,
        ROUTER_TUNNEL_SUBNET="10.70.0.0/16",
        PUBLIC_BASE_URL="https://pingota.example",
    )
    @mock.patch("apps.network.tunguard.server_public_key", return_value="AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8=")
    def test_install_script_uses_registered_peer_keys_and_verifies_tunnel(self, _server_key):
        router = SimpleNamespace(
            tunnel_public_key=base64.b64encode(bytes(range(32))).decode("ascii"),
            tunnel_private_key=encrypt("router-private-key"),
            tunnel_address="10.70.0.2",
            install_token="one-time-token",
            api_user="pingota-ab12",
            api_password=encrypt("router-api-password"),
            hotspot_interface="bridge",
            name="AP North",
            isp=SimpleNamespace(name="North ISP", slug="north"),
        )

        script = install_script(router)

        self.assertIn('private-key="router-private-key"', script)
        self.assertIn('public-key="AAECAwQFBgcICQoLDA0ODxAREhMUFRYXGBkaGxwdHh8="', script)
        self.assertIn('allowed-address="10.70.0.1/32"', script)
        self.assertIn("endpoint-address=vpn.pingota.example endpoint-port=13231", script)
        self.assertIn("login-by=mac,cookie,http-chap,http-pap", script)
        self.assertNotIn("http-pap,https", script)
        self.assertNotIn("ssl-certificate", script)
        self.assertNotIn("/certificate/sign", script)
        self.assertIn('api available-from="10.70.0.1/32"', script)
        self.assertIn("/tool/fetch", script)
        # Hosts that filter ICMP would strand onboarding; the panel probes 8728 instead.
        self.assertNotIn("/ping ", script)
        self.assertIn("one-time-token", script)
        # The captive portal is created here so the ISP never configures it by hand.
        self.assertIn('interface="bridge" profile="pingota"', script)
        self.assertIn('dst-host="pingota.example"', script)
        self.assertIn("/portal/north/hotspot/login.html", script)
        # keep-result=yes: with no, RouterOS deletes the download and the old
        # login page stays in place.
        self.assertIn('dst-path="hotspot/login.html" keep-result=yes', script)
        # Both fetches share one line: RouterOS drops queued input while a
        # fetch is still connecting, which split the report URL last time.
        self.assertIn("keep-result=no; /tool/fetch", script)

    @mock.patch("apps.network.tunguard.urllib.request.urlopen")
    def test_register_router_uses_hex_key_and_single_host_route(self, urlopen):
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = b'{"success":true}'
        urlopen.return_value = response
        public_key = base64.b64encode(bytes(range(32))).decode("ascii")
        router = SimpleNamespace(
            tunnel_public_key=public_key,
            tunnel_address="10.70.0.2",
            name="AP North",
            isp=SimpleNamespace(name="North ISP"),
        )

        register_router(router)

        request = urlopen.call_args.args[0]
        self.assertEqual(request.full_url, "http://tunguard.test:9000/api/peer/add")
        self.assertEqual(request.get_header("X-api-key"), "test-api-key")
        self.assertEqual(
            json.loads(request.data),
            {
                "public_key": bytes(range(32)).hex(),
                "allowed_ip": "10.70.0.2/32",
                "device_name": "Pingota: North ISP / AP North",
            },
        )

    @mock.patch("apps.network.tunguard.urllib.request.urlopen")
    def test_server_key_is_converted_from_tunguard_hex_to_routeros_base64(self, urlopen):
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = (
            b'{"public_key":"000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f"}'
        )
        urlopen.return_value = response

        self.assertEqual(server_public_key(), base64.b64encode(bytes(range(32))).decode("ascii"))


    def test_query_words_are_not_attributes(self):
        from apps.network.mikrotik import RouterOSClient

        self.assertEqual(
            RouterOSClient._sentence("/ip/hotspot/user/print", {"?name": "pg-a45e601c920b"}),
            ["/ip/hotspot/user/print", "?name=pg-a45e601c920b"],
        )

    def test_attributes_and_item_ids_keep_their_prefix(self):
        from apps.network.mikrotik import RouterOSClient

        self.assertEqual(
            RouterOSClient._sentence(
                "/ip/hotspot/user/add",
                {"name": "pg-x", "limit_uptime": "60m", ".id": "*1", "skip": None},
            ),
            ["/ip/hotspot/user/add", "=name=pg-x", "=limit-uptime=60m", "=.id=*1"],
        )


@override_settings(FIELD_ENCRYPTION_KEY=TEST_KEY)
class HealthHysteresisTests(TestCase):
    """One timeout is not an outage."""

    def setUp(self):
        from apps.network.mikrotik import _health_misses

        _health_misses.clear()
        self.isp = Isp.objects.create(name="Net", slug="net")
        self.router = Router.objects.create(
            isp=self.isp, name="AP1", status="connected", last_status="online"
        )

    @mock.patch("core.alerts.notify_router_down")
    @mock.patch("apps.network.mikrotik.RouterConnection")
    def test_one_timeout_keeps_the_badge_and_stays_quiet(self, connection, notify):
        connection.side_effect = RouterError("10.100.0.2:8728 unreachable")

        self.assertFalse(record_health(self.router))
        self.router.refresh_from_db()
        self.assertEqual(self.router.last_status, "online")
        notify.assert_not_called()

        self.assertFalse(record_health(self.router))
        self.router.refresh_from_db()
        self.assertIn("unreachable", self.router.last_status)
        notify.assert_called_once()

    @mock.patch("core.alerts.notify_router_down")
    @mock.patch("apps.network.mikrotik.RouterConnection")
    def test_repeated_failures_do_not_repeat_the_alert(self, connection, notify):
        connection.side_effect = RouterError("timed out")

        for _ in range(5):
            record_health(self.router)

        notify.assert_called_once()

    @mock.patch("core.alerts.notify_router_up")
    @mock.patch("core.alerts.notify_router_down")
    @mock.patch("apps.network.mikrotik.RouterConnection")
    def test_recovery_alerts_once(self, connection, down, up):
        connection.side_effect = RouterError("timed out")
        record_health(self.router)
        record_health(self.router)
        down.assert_called_once()

        api = connection.return_value.__enter__.return_value
        api.command.side_effect = lambda cmd, **kwargs: {
            "/system/identity/print": [{"name": "MikroTik"}],
            "/system/resource/print": [{"cpu-load": "5"}],
            "/ip/hotspot/active/print": [],
        }[cmd]
        connection.side_effect = None

        self.assertTrue(record_health(self.router))
        self.assertTrue(record_health(self.router))

        self.router.refresh_from_db()
        self.assertEqual(self.router.last_status, "online")
        up.assert_called_once()

    @mock.patch("core.alerts.notify_router_down")
    @mock.patch("apps.network.mikrotik.RouterConnection")
    def test_a_success_resets_the_count(self, connection, notify):
        api = connection.return_value.__enter__.return_value
        api.command.side_effect = lambda cmd, **kwargs: {
            "/system/identity/print": [{"name": "MikroTik"}],
            "/system/resource/print": [{"cpu-load": "5"}],
            "/ip/hotspot/active/print": [],
        }[cmd]

        record_health(self.router)
        connection.side_effect = RouterError("timed out")
        record_health(self.router)
        self.router.refresh_from_db()

        self.assertEqual(self.router.last_status, "online")
        notify.assert_not_called()


class TunnelEndpointHostTests(SimpleTestCase):
    def test_strips_the_parts_routeros_rejects(self):
        from config.settings import _tunnel_endpoint_host

        self.assertEqual(_tunnel_endpoint_host("193.181.215.176"), "193.181.215.176")
        self.assertEqual(_tunnel_endpoint_host("http://193.181.215.176:9000"), "193.181.215.176")
        self.assertEqual(_tunnel_endpoint_host("vpn.pingota.example:13231/"), "vpn.pingota.example")
        self.assertEqual(_tunnel_endpoint_host("  vpn.pingota.example  "), "vpn.pingota.example")
        self.assertEqual(_tunnel_endpoint_host("fd00::1"), "fd00::1")
