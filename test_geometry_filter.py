import unittest

from services.postprocess_service.geometry_filter import validate_detection_geometry


class GeometryFilterTests(unittest.TestCase):
    def test_valid_invalid_and_geometryless(self):
        good = {"width": 10, "length": 30, "center_x": 0.4, "center_y": 0.8}
        bad_size = {"width": 0, "length": 20}
        bad_center = {"center_x": 1.1}
        no_geometry = {"targetName": "example", "score": 0.8}
        kept, stats = validate_detection_geometry(
            [good, bad_size, bad_center, no_geometry]
        )
        self.assertEqual(kept, [good, no_geometry])
        self.assertEqual(stats["input_count"], 4)
        self.assertEqual(stats["checked_count"], 3)
        self.assertEqual(stats["skipped_count"], 1)
        self.assertEqual(stats["rejected_count"], 2)
        self.assertEqual(stats["retained_count"], 2)
        self.assertEqual(sum(stats["rejection_reasons"].values()), 2)

    def test_invalid_numbers_and_empty_input(self):
        kept, stats = validate_detection_geometry(
            [{"width": True}, {"length": "bad"}, {"center_y": float("nan")}]
        )
        self.assertEqual(kept, [])
        self.assertEqual(stats["rejected_count"], 3)
        self.assertEqual(validate_detection_geometry([])[1]["retained_count"], 0)

    def test_missing_and_boundary_values(self):
        items = [
            {"width": None, "center_x": "", "score": 0.7},
            {"width": "10", "center_x": 0, "center_y": 1},
        ]
        kept, stats = validate_detection_geometry(items)
        self.assertEqual(kept, items)
        self.assertEqual(stats["skipped_count"], 1)
        self.assertEqual(stats["checked_count"], 1)


if __name__ == "__main__":
    unittest.main()
