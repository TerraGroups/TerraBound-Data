"""Unit tests for etl/china_villages helper modules."""
from pathlib import Path
import struct
import sys
import tempfile
import unittest

from shapely.geometry import Point

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "etl"))
sys.path.insert(0, str(ROOT))

from china_villages import authority, crs_detector, dbf_reader, province_rules  # noqa: E402


class ChinaVillagesTests(unittest.TestCase):
    def test_authority_mojibake_and_name_normalization(self):
        # Simulate GBK Chinese text decoded as 2-byte UTF-8 sequences ('台营')
        repaired, changed = authority.repair_utf8_gbk_mojibake("台营".encode("gbk").decode("utf-8"))
        self.assertEqual((repaired, changed), ("台营", True))

        clean, unchanged = authority.repair_utf8_gbk_mojibake("粤海街道")
        self.assertEqual((clean, unchanged), ("粤海街道", False))

        self.assertEqual(authority.norm_zh_name("粤海街道"), "粤海")
        self.assertEqual(authority.norm_zh_name("海珠社区居委会"), "海珠")
        self.assertEqual(authority.norm_zh_name("沙河街道(1)"), "沙河")
        self.assertEqual(authority.norm_zh_name_loose("第一社区"), "一")
        self.assertEqual(authority.norm_zh_name_loose("朝阳第一村"), "朝阳一")

        self.assertEqual(authority.fallback_en_name("Yuehai"), "Yuehai")
        self.assertEqual(authority.fallback_en_name("", "C1"), "C1")
        en = authority.fallback_en_name("海珠社区")
        if authority.lazy_pinyin is not None:
            self.assertEqual(en, "HaiZhu Community")

    def test_crs_detector_conversions_and_geometry_transform(self):
        self.assertFalse(crs_detector.is_out_of_china(116.404, 39.915))
        self.assertTrue(crs_detector.is_out_of_china(0.0, 0.0))
        self.assertEqual(crs_detector.wgs84_to_gcj02(0.0, 0.0), (0.0, 0.0))

        gcj_lon, gcj_lat = crs_detector.wgs84_to_gcj02(116.404, 39.915)
        offset_m = crs_detector.approx_deg_to_meters(
            ((gcj_lon - 116.404) ** 2 + (gcj_lat - 39.915) ** 2) ** 0.5,
            39.915,
        )
        self.assertGreater(offset_m, 100.0)

        wgs_lon, wgs_lat = crs_detector.gcj02_to_wgs84(gcj_lon, gcj_lat)
        self.assertAlmostEqual(wgs_lon, 116.404, places=5)
        self.assertAlmostEqual(wgs_lat, 39.915, places=5)

        bd_lon, bd_lat = gcj_lon + 0.0065, gcj_lat + 0.006
        rec_lon, rec_lat = crs_detector.bd09_to_wgs84(bd_lon, bd_lat)
        self.assertLess(abs(rec_lon - 116.404), 0.001)
        self.assertLess(abs(rec_lat - 39.915), 0.001)

        transformed = crs_detector.apply_transform_to_geom(Point(gcj_lon, gcj_lat), "gcj02_to_wgs84")
        self.assertAlmostEqual(transformed.x, 116.404, places=5)
        self.assertAlmostEqual(transformed.y, 39.915, places=5)

        same = Point(10.0, 20.0)
        self.assertIs(crs_detector.apply_transform_to_geom(same, "identity"), same)

    def test_province_rules_registry_and_field_pickers(self):
        self.assertEqual(len(province_rules.PROVINCES), 33)
        self.assertEqual(len({p.code for p in province_rules.PROVINCES}), 33)
        self.assertEqual(len({p.slug for p in province_rules.PROVINCES}), 33)
        self.assertEqual(len({p.zip_file for p in province_rules.PROVINCES}), 33)
        self.assertEqual(province_rules.PROVINCES_BY_SLUG["guangdong"].code, "440000")

        attrs = {
            "省代码": "440000",
            "村名": "None",
            "NAME": " 海珠社区 ",
        }
        self.assertEqual(province_rules.pick_field(attrs, "province_code"), "440000")
        self.assertEqual(province_rules.pick_field(attrs, "village_name"), "海珠社区")
        self.assertEqual(province_rules.pick_field(attrs, "township_name"), "")

        self.assertEqual(province_rules.clean_code_str("440305007001.0"), "440305007001")
        self.assertEqual(province_rules.clean_code_str("null"), "")
        self.assertEqual(province_rules.clean_code_str(None), "")

    def test_dbf_reader_recovers_truncated_utf8_header(self):
        with tempfile.TemporaryDirectory() as tmp:
            dbf_path = Path(tmp) / "test.dbf"
            raw_field = "省级区".encode("utf-8").ljust(11, b"\x00")
            header_len = 32 + 32 + 1
            record_len = 1 + 12
            hdr = bytearray(32)
            hdr[0] = 0x03
            struct.pack_into("<I", hdr, 4, 1)
            struct.pack_into("<H", hdr, 8, header_len)
            struct.pack_into("<H", hdr, 10, record_len)

            desc = bytearray(32)
            desc[:11] = raw_field
            desc[11] = ord("C")
            desc[16] = 12
            desc[17] = 0

            record = b" " + b"440000".ljust(12, b" ")
            dbf_path.write_bytes(bytes(hdr) + bytes(desc) + b"\r" + record + b"\x1a")

            num_rec, hlen, rlen, fields = dbf_reader.read_dbf_header(dbf_path)
            self.assertEqual((num_rec, hlen, rlen), (1, header_len, record_len))
            self.assertEqual(len(fields), 1)
            self.assertEqual(fields[0].name, "省级区划")
            self.assertTrue(fields[0].truncated_or_repaired)


if __name__ == "__main__":
    unittest.main()
