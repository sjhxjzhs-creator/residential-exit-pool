"""Offline unit tests: python3 -m unittest discover tests"""
import base64
import os
import sys
import unittest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
import agent  # noqa: E402

OVPN = """client
dev tun
proto tcp
remote 203.0.113.7 443
cipher AES-128-CBC
auth SHA1
<ca>
-----BEGIN CERTIFICATE-----
FAKE
-----END CERTIFICATE-----
</ca>
<cert>
-----BEGIN CERTIFICATE-----
FAKE
-----END CERTIFICATE-----
</cert>
<key>
-----BEGIN PRIVATE KEY-----
FAKE
-----END PRIVATE KEY-----
</key>
"""

HEADER = ("#HostName,IP,Score,Ping,Speed,CountryLong,CountryShort,"
          "NumVpnSessions,Uptime,TotalUsers,TotalTraffic,LogType,Operator,"
          "Message,OpenVPN_ConfigData_Base64")


def make_csv():
    b64 = base64.b64encode(OVPN.encode()).decode()
    row = ("public-vpn-1,203.0.113.7,1000,10,100000000,Japan,JP,5,100,"
           "10,1000,2weeks,op,,%s" % b64)
    return "*vpn_servers\n%s\n%s\n*\n" % (HEADER, row)


class TestAgent(unittest.TestCase):
    def test_parse_rows_filters_country(self):
        raw = make_csv()
        self.assertEqual(len(agent.parse_rows(raw, "JP")), 1)
        self.assertEqual(len(agent.parse_rows(raw, "KR")), 0)

    def test_parse_ovpn(self):
        o = agent.parse_ovpn(base64.b64encode(OVPN.encode()).decode())
        self.assertEqual(o["server"], "203.0.113.7")
        self.assertEqual(o["port"], 443)
        self.assertEqual(o["proto"], "tcp")
        self.assertIn("BEGIN CERTIFICATE", o["ca"])

    def test_tier_of(self):
        self.assertEqual(agent.tier_of({"proxy": False, "hosting": False}), 0)
        self.assertEqual(agent.tier_of({"proxy": True, "hosting": False}), 1)
        self.assertEqual(agent.tier_of(None), 2)
        self.assertEqual(agent.tier_of({"proxy": False, "hosting": True}), 3)

    def test_safe_token_rejects_yaml_injection(self):
        self.assertTrue(agent.safe_token("AES-128-CBC"))
        self.assertFalse(agent.safe_token('x"\nmalicious: true'))
        self.assertFalse(agent.safe_token(""))

    def test_pool_and_yaml(self):
        raw = make_csv()
        verdicts = {"203.0.113.7": {"proxy": False, "hosting": False}}
        pool, cand = agent.build_country_pool(
            raw, "JP", top_n=8, min_main=3, tcp_only=True,
            verdicts=verdicts, probe=False, probe_timeout=1)
        self.assertEqual(cand, 1)
        self.assertEqual(len(pool), 1)
        yaml = agent.render_mihomo({"JP": pool}, "2026-12-13T00:00:00Z")
        self.assertIn("type: openvpn", yaml)
        self.assertIn("Residential-JP", yaml)
        self.assertIn("MATCH,Select", yaml)


if __name__ == "__main__":
    unittest.main()
