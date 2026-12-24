import unittest

from world_aspect_retry import exact_size


class AspectTests(unittest.TestCase):
    def test_all_actual_source_formats_preserve_aspect_and_pixel_budget(self):
        expected={(320,240):[336,252],(320,200):[336,210],(448,240):[392,210]}
        for native,processed in expected.items():
            result=exact_size(native)
            self.assertEqual(result['processed_wh'],processed)
            self.assertTrue(result['aspect_preserved'])
            self.assertLessEqual(result['pixel_count'],336*252)
            self.assertEqual(result['patch_tokens'],processed[0]*processed[1]//196)

    def test_portrait_and_invalid_sizes(self):
        self.assertEqual(exact_size((240,320))['processed_wh'],[252,336])
        with self.assertRaises(ValueError):
            exact_size((0,240))
        with self.assertRaises(ValueError):
            exact_size((10000,1),area_budget=100)


if __name__=='__main__':
    unittest.main()
