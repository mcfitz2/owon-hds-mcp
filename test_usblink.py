"""UsbLink's buffering, against fake bulk endpoints: no scope or libusb needed.

    python3 -m unittest test_usblink
"""
import unittest

from hds import UsbLink


class Timeout(Exception):
    pass


class FakeIn:
    """Returns queued transfers one per read(), then times out."""

    def __init__(self, transfers):
        self.transfers = list(transfers)
        self.reads = 0

    def read(self, size, timeout):
        self.reads += 1
        if not self.transfers:
            raise Timeout()
        data = self.transfers.pop(0)
        assert len(data) <= size
        return bytearray(data)


class FakeOut:
    def __init__(self):
        self.written = []

    def write(self, data, timeout):
        self.written.append(bytes(data))
        return len(data)


def link(transfers):
    return UsbLink(FakeIn(transfers), FakeOut(), timeout_error=Timeout)


class UsbLinkTest(unittest.TestCase):
    def test_read_keeps_the_rest_of_a_transfer(self):
        u = link([b"\x58\x02\x00\x00" + b"x" * 600])
        self.assertEqual(u.read(4), b"\x58\x02\x00\x00")
        self.assertEqual(u.read(600), b"x" * 600)
        self.assertEqual(u.ep_in.reads, 1)

    def test_read_across_transfers(self):
        u = link([b"OWON,HDS2", b"42S,123,V11.1.1\n"])
        got = b""
        while not got.endswith(b"\n"):
            got += u.read(4096)
        self.assertEqual(got, b"OWON,HDS242S,123,V11.1.1\n")

    def test_read_times_out_empty(self):
        self.assertEqual(link([]).read(10), b"")

    def test_reset_input_buffer_drops_stale_data(self):
        u = link([b"stale1", b"stale2"])
        u.read(2)                       # leaves "ale1" buffered
        u.reset_input_buffer()
        self.assertEqual(u.read(10), b"")

    def test_reset_input_buffer_is_bounded(self):
        u = link([b"x"] * 1000)         # a device that never stops sending
        u.reset_input_buffer()
        self.assertEqual(u.ep_in.reads, UsbLink.DRAIN_MAX)

    def test_write(self):
        u = link([])
        u.write(b"*IDN?\n")
        u.flush()
        self.assertEqual(u.ep_out.written, [b"*IDN?\n"])

    def test_close_disposes_once(self):
        calls = []
        u = UsbLink(FakeIn([]), FakeOut(), dispose=lambda: calls.append(1), timeout_error=Timeout)
        u.close()
        u.close()
        self.assertEqual(calls, [1])


if __name__ == "__main__":
    unittest.main()
