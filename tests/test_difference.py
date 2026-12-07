"""Couchy LPIPS's score (couchy_agent/difference.py) on small pictures.

Runs only with torch and lpips installed, which ComfyUI and the pack's
requirements.txt bring; skipped otherwise. The first run downloads the
AlexNet weights lpips builds on (torchvision's, about 230 MB):

    pip install torch torchvision lpips
    python3 -m unittest tests.test_difference
"""

import unittest

try:
    import torch
    import lpips  # noqa: F401
except ImportError:
    torch = None

from couchy_agent import difference


def picture(seed, h=64, w=64, batch=1):
    """A ComfyUI IMAGE (batch, height, width, RGB in 0..1) of smooth shapes,
    as a picture has: an 8 x 8 grid of random colours, scaled up. Noise
    would do badly, as two noise fields look alike to LPIPS."""
    g = torch.Generator().manual_seed(seed)
    small = torch.rand((batch, 3, 8, 8), generator=g)
    return resized(small.permute(0, 2, 3, 1), h, w)


def resized(image, h, w):
    x = torch.nn.functional.interpolate(image.permute(0, 3, 1, 2), size=(h, w), mode="bicubic", align_corners=False)
    return x.clamp(0, 1).permute(0, 2, 3, 1)


@unittest.skipIf(torch is None, "needs torch and lpips")
class Score(unittest.TestCase):
    def test_the_same_picture_scores_about_zero(self):
        a = picture(1)
        self.assertLess(difference.score(a, a.clone()), 0.01)

    def test_different_pictures_score_more_the_same_either_way(self):
        a, b = picture(1), picture(2)
        ab, ba = difference.score(a, b), difference.score(b, a)
        self.assertGreater(ab, 0.01)
        self.assertAlmostEqual(ab, ba, places=5)

    def test_a_picture_scores_further_from_another_than_from_itself_a_little_blurred(self):
        a = picture(1)
        blurred = torch.nn.functional.avg_pool2d(a.permute(0, 3, 1, 2), 3, 1, 1).permute(0, 2, 3, 1)
        self.assertLess(difference.score(a, blurred), difference.score(a, picture(2)))

    def test_different_sizes_are_scored_at_the_smaller(self):
        a = picture(1, 64, 64)
        big = resized(a, 128, 128)
        self.assertLess(difference.score(a, big), 0.01)
        self.assertAlmostEqual(difference.score(a, big), difference.score(big, a), places=5)
        self.assertGreater(difference.score(picture(2, 96, 64), picture(3, 64, 80)), 0.01)

    def test_a_batch_of_one_is_scored_against_each_picture(self):
        a, batch = picture(1), picture(2, batch=3)
        self.assertGreater(difference.score(a, batch), 0.01)
        self.assertLess(difference.score(a.expand(3, -1, -1, -1), a.expand(3, -1, -1, -1).clone()), 0.01)
        with self.assertRaises(ValueError):
            difference.score(picture(1, batch=2), batch)

    def test_a_picture_too_small_for_the_network_says_so(self):
        self.assertGreater(difference.score(picture(1, 32, 32), picture(2, 32, 40)), 0.01)
        with self.assertRaisesRegex(ValueError, "at least 32 pixels"):
            difference.score(picture(1, 24, 64), picture(2))

    def test_the_network_loads_once(self):
        self.assertIs(difference.model(), difference.model())


if __name__ == "__main__":
    unittest.main()
