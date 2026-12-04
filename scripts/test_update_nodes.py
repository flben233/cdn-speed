import contextlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
from urllib.parse import urlsplit

import update_nodes as updater


class NodeUpdateTests(unittest.TestCase):
    def test_dns_follows_cname_and_filters_other_names_and_families(self):
        result = {
            "status": "finished",
            "statusCodeName": "NOERROR",
            "answers": [
                {"name": "cdn.example.", "type": "CNAME", "value": "edge.example."},
                {"name": "edge.example.", "type": "A", "value": "8.8.8.8"},
                {"name": "edge.example.", "type": "A", "value": "127.0.0.1"},
                {"name": "edge.example.", "type": "AAAA", "value": "2606:4700::1111"},
                {"name": "other.example.", "type": "A", "value": "8.8.4.4"},
            ],
        }
        self.assertEqual(updater.dns_candidates(result, "cdn.example", "A", 4), {"8.8.8.8"})
        self.assertEqual(
            updater.dns_candidates(result, "cdn.example", "AAAA", 6),
            {"2606:4700::1111"},
        )

    def test_domestic_slot_requires_expected_asn_and_location(self):
        slot = updater.slot_for("电信 江苏")
        info = {"country": "CN", "regions": ["Jiangsu"], "asn": 4134}
        self.assertTrue(slot.matches_ip(info))
        self.assertFalse(slot.matches_ip({**info, "asn": 4837}))
        self.assertFalse(slot.matches_ip({**info, "asn": None}))
        self.assertFalse(slot.matches_ip({**info, "regions": ["Zhejiang"]}))
        self.assertFalse(slot.matches_probe({"country": "CN", "city": "Nanjing", "asn": 4837}))

    def test_local_mmdb_records_support_both_families_and_missing_data(self):
        city = {
            "country": {"iso_code": "CN"},
            "city": {"names": {"en": "Nanjing"}},
            "subdivisions": [{"names": {"en": "Jiangsu"}}],
        }
        ips = ("8.8.8.8", "2606:4700::1111")
        city_db = dict.fromkeys(ips, city)
        asn_db = dict.fromkeys(ips, {"autonomous_system_number": 4134})
        slot = updater.slot_for("电信 江苏南京")
        for ip in ips:
            self.assertTrue(slot.matches_ip(updater.lookup(city_db, asn_db, ip)))
        self.assertFalse(slot.matches_ip(updater.lookup(city_db, asn_db, "1.1.1.1")))

    def test_official_configs_match_apk_patterns_and_all_slots(self):
        for filename, source, version in updater.CONFIGS:
            with self.subTest(filename=filename):
                config = json.loads((updater.ROOT / "conf" / filename).read_text())
                self.assertTrue(updater.allowed_url(config["url"], source.hosts))
                self.assertIsNotNone(source.apk_path.fullmatch(urlsplit(config["url"]).path))
                for node in config["servers"]:
                    self.assertIsNotNone(updater.public_ip(node["ip"], version))
                    self.assertIsInstance(updater.slot_for(node["name"]), updater.Slot)

    def test_discovery_rejects_unapproved_redirect_before_contact(self):
        updater.discover.cache_clear()
        self.addCleanup(updater.discover.cache_clear)
        response = type("Response", (), {
            "status": 302,
            "headers": {"Location": "https://unapproved.example/anything.apk"},
        })()
        with patch.dict(updater.os.environ, {"GENSHIN_DOWNLOAD_ENDPOINT": ""}), patch.object(
            updater, "request", return_value=contextlib.nullcontext(response)
        ) as request:
            with self.assertRaisesRegex(ValueError, "未允许"):
                updater.discover(updater.GENSHIN)
        request.assert_called_once()

    def test_older_official_version_leaves_current_config_intact(self):
        current = updater.ROOT / "conf" / "nodes.json"
        original = current.read_bytes()
        old_url = json.loads(original)["url"].replace("7.1.0.apk", "7.0.0.apk")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / current.name
            path.write_bytes(original)
            with patch.object(updater, "discover", return_value=old_url), patch.object(
                updater, "choose_node"
            ) as choose_node:
                with self.assertRaisesRegex(ValueError, "低于当前配置"):
                    updater.refresh(path, updater.GENSHIN, 4, None)
                choose_node.assert_not_called()
            self.assertEqual(path.read_bytes(), original)

    def test_update_is_atomic_per_config_and_second_pass_is_stable(self):
        original = {
            "url": "https://old.example/file.apk",
            "servers": [
                {"name": "电信 北京", "ip": "8.8.8.8"},
                {"name": "联通 四川成都", "ip": "8.8.4.4"},
            ],
        }
        new_url = "https://cdn.example/new.apk"
        with tempfile.TemporaryDirectory() as directory, contextlib.redirect_stdout(io.StringIO()):
            path = Path(directory) / "nodes.json"
            path.write_text(json.dumps(original))
            before = path.read_bytes()
            with patch.object(updater, "discover", return_value=new_url):
                with patch.object(updater, "choose_node", side_effect=[
                    ("1.1.1.1", "test"),
                    ValueError("probe unavailable"),
                ]):
                    self.assertFalse(updater.refresh(path, updater.GENSHIN, 4, None))
                self.assertEqual(path.read_bytes(), before)
                choices = [("1.1.1.1", "test"), ("1.0.0.1", "test")]
                with patch.object(updater, "choose_node", side_effect=choices * 2):
                    self.assertTrue(updater.refresh(path, updater.GENSHIN, 4, None))
                    updated = json.loads(path.read_text())
                    self.assertEqual(updated["url"], new_url)
                    self.assertEqual([node["ip"] for node in updated["servers"]], ["1.1.1.1", "1.0.0.1"])
                    stamp = path.stat().st_ino
                    self.assertTrue(updater.refresh(path, updater.GENSHIN, 4, None))
                    self.assertEqual(path.stat().st_ino, stamp)


if __name__ == "__main__":
    unittest.main()
