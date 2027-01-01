import unittest


class TimeZoneTests(unittest.TestCase):
    def test_fractional_offsets(self):
        from custom_components.sigen.calculated_sensor import SigenergyCalculations

        for offset, expected in ((330, "GMT+5:30"), (345, "GMT+5:45"), (-210, "GMT-3:30"),
                                 (-30, "GMT-0:30"), (60, "GMT+1"), (0, "GMT+0"), (None, None)):
            assert SigenergyCalculations.minutes_to_gmt(offset) == expected
