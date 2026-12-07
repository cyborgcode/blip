import unittest

from linkdesk import layout as L

DESK = [{'x': 0, 'y': 0, 'width': 1920, 'height': 1080}]
LAPTOP = (1366, 768)


class LayoutTests(unittest.TestCase):
    def test_zone_right_clipped_to_overlap(self):
        z = L.zones(DESK, LAPTOP, {'side': 'right', 'offset': 100})
        self.assertEqual(len(z), 1)
        self.assertEqual((z[0]['x0'], z[0]['y0'], z[0]['x1'], z[0]['y1']), (1919, 100, 1920, 868))

    def test_zone_none_when_not_touching(self):
        self.assertEqual(L.zones(DESK, LAPTOP, {'side': 'right', 'offset': 5000}), [])

    def test_entry_right(self):
        self.assertEqual(L.entry_point(1919, 500, DESK, LAPTOP, {'side': 'right', 'offset': 100}), (2, 400))

    def test_entry_left_from_peer_side(self):
        lay = L.mirror({'side': 'right', 'offset': 100})
        self.assertEqual(lay, {'side': 'left', 'offset': -100})
        laptop_mons = [{'x': 0, 'y': 0, 'width': 1366, 'height': 768}]
        # Laptop's left edge at y=400 maps back to the desktop's right edge at y=500.
        self.assertEqual(L.entry_point(0, 400, laptop_mons, (1920, 1080), lay), (1917, 500))
        z = L.zones(laptop_mons, (1920, 1080), lay)
        self.assertEqual((z[0]['x0'], z[0]['y0'], z[0]['x1'], z[0]['y1']), (0, 0, 1, 768))

    def test_round_trip_is_consistent(self):
        lay = {'side': 'bottom', 'offset': -200}
        px, py = L.entry_point(900, 1079, DESK, LAPTOP, lay)
        back = L.entry_point(px, 0, [{'x': 0, 'y': 0, 'width': 1366, 'height': 768}], (1920, 1080), L.mirror(lay))
        self.assertEqual((px, py), (1100, 2))
        self.assertEqual(back, (900, 1077))

    def test_two_monitors_only_outer_edge(self):
        mons = [{'x': 0, 'y': 0, 'width': 1920, 'height': 1080}, {'x': 1920, 'y': 0, 'width': 1280, 'height': 1024}]
        z = L.zones(mons, LAPTOP, {'side': 'right', 'offset': 0})
        self.assertEqual(len(z), 1)
        self.assertEqual(z[0]['x0'], 3199)
        self.assertEqual(z[0]['y1'], 768)

    def test_snap(self):
        self.assertEqual(L.snap((1920, 1080), LAPTOP, 1990, 120)['side'], 'right')
        self.assertEqual(L.snap((1920, 1080), LAPTOP, -1300, 300)['side'], 'left')
        self.assertEqual(L.snap((1920, 1080), LAPTOP, 400, 1150), {'side': 'bottom', 'offset': 400})
        # Dragged far away, the screens still touch along a usable stretch of edge.
        for px, py in ((1920, 5000), (-9000, 300), (100, -9000)):
            s = L.snap((1920, 1080), LAPTOP, px, py)
            z = L.zones(DESK, LAPTOP, s)
            self.assertTrue(z, s)
            length = max(z[0]['x1'] - z[0]['x0'], z[0]['y1'] - z[0]['y0'])
            self.assertGreaterEqual(length, 100, s)


if __name__ == '__main__':
    unittest.main()
