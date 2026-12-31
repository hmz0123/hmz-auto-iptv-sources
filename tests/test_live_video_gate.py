# -*- coding: utf-8 -*-
"""直播源视频轨门禁离线单测：拒绝纯音频 HLS 与冻结/回放流"""
import datetime
import unittest

from core.live import (
    TS_PES_CORRUPT_RATIO_LIMIT,
    _hls_is_stale_or_audio_only,
    _is_radio_channel_name,
    _ts_has_video_stream,
    _ts_pes_corrupt_ratio,
)


def make_ts_packet(pid, section, pusi=True):
    """构造一个 188 字节 MPEG-TS 包：PUSI 时带 1 字节 pointer_field"""
    pkt = bytearray(188)
    pkt[0] = 0x47
    pkt[1] = (0x40 if pusi else 0x00) | ((pid >> 8) & 0x1F)
    pkt[2] = pid & 0xFF
    pkt[3] = 0x10  # payload_only
    body = (b"\x00" + section) if pusi else section
    pkt[4:4 + len(body)] = body[:184]
    return bytes(pkt)


def make_ts_with_stream_type(stream_type):
    """构造含 PAT + 单路 ES（指定 stream_type）的 TS 分片"""
    pmt_pid = 0x1000
    es_pid = 0x0100
    pat = bytearray(
        [0x00, 0xB0, 0x0D, 0x00, 0x01, 0xC1, 0x00, 0x00, 0x00, 0x01,
         0xE0 | (pmt_pid >> 8), pmt_pid & 0xFF] + [0] * 4
    )
    es = [stream_type, 0xE0 | (es_pid >> 8), es_pid & 0xFF, 0xF0, 0x00]
    pmt = bytearray(
        [0x02, 0xB0, 0x00, 0x00, 0x01, 0xC1, 0x00, 0x00,
         0xE0, 0x00, 0xF0, 0x00] + es + [0] * 4
    )
    pmt[2] = len(pmt) - 3  # section_length
    # _ts_has_video_stream 要求至少 4 个 188 字节 TS 包才解析 PAT/PMT，补齐空包
    return make_ts_packet(0, pat) + make_ts_packet(pmt_pid, pmt) + b"\x00" * (188 * 2)


class LiveVideoGateTests(unittest.TestCase):
    def test_stale_program_date_time_rejected(self):
        m3u8 = (
            "#EXTM3U\n#EXT-X-TARGETDURATION:8\n"
            "#EXT-X-PROGRAM-DATE-TIME:2025-12-30T11:12:11+0800\n"
            "#EXTINF:8.00\nseg.ts\n"
        )
        self.assertTrue(_hls_is_stale_or_audio_only(m3u8))

    def test_fresh_program_date_time_accepted(self):
        now = datetime.datetime.now(datetime.timezone(datetime.timedelta(hours=8))).strftime("%Y-%m-%dT%H:%M:%S+0800")
        m3u8 = f"#EXTM3U\n#EXT-X-PROGRAM-DATE-TIME:{now}\n#EXTINF:8.00\nseg.ts\n"
        self.assertFalse(_hls_is_stale_or_audio_only(m3u8))

    def test_audio_only_master_rejected(self):
        m3u8 = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=128000,CODECS="mp4a.40.2"\nradio.m3u8\n'
        self.assertTrue(_hls_is_stale_or_audio_only(m3u8))

    def test_video_master_accepted(self):
        m3u8 = (
            '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=2800000,RESOLUTION=1920x1080,'
            'CODECS="avc1.640028,mp4a.40.2"\nvideo.m3u8\n'
        )
        self.assertFalse(_hls_is_stale_or_audio_only(m3u8))

    def test_ts_h264_detected(self):
        self.assertTrue(_ts_has_video_stream(make_ts_with_stream_type(0x1B)))

    def test_ts_h265_detected(self):
        self.assertTrue(_ts_has_video_stream(make_ts_with_stream_type(0x24)))

    def test_ts_audio_only_rejected(self):
        self.assertFalse(_ts_has_video_stream(make_ts_with_stream_type(0x0F)))

    def test_unparsable_ts_not_rejected(self):
        self.assertIsNone(_ts_has_video_stream(b"\x00" * 1024))

    def test_radio_channel_exemption(self):
        self.assertTrue(_is_radio_channel_name("山东体育休闲广播"))

    def test_pes_start_code_corruption_detected(self):
        normal = make_ts_with_stream_type(0x1B) + make_ts_packet(0x0100, b"\x00" * 180, pusi=False)
        self.assertLess(_ts_pes_corrupt_ratio(normal), TS_PES_CORRUPT_RATIO_LIMIT)
        corrupted = b"".join(
            make_ts_packet(0x0100, b"\x00\x00\x01" * 60, pusi=False) for _ in range(4)
        )
        self.assertGreater(_ts_pes_corrupt_ratio(corrupted), TS_PES_CORRUPT_RATIO_LIMIT)

        self.assertTrue(_is_radio_channel_name("音乐之声 FM99.7"))
        self.assertFalse(_is_radio_channel_name("福州广播电视台新闻综合频道"))
        self.assertFalse(_is_radio_channel_name("浙江卫视"))


if __name__ == "__main__":
    unittest.main()
