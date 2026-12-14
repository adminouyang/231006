# -*- coding: utf-8 -*-
"""离线自检：不联网，验证解析 / 改名 / 分组 / 阈值 / 输出逻辑。

运行： python py/TV/main.py --self-test
"""

from __future__ import annotations

import tempfile
import time
from pathlib import Path

from .blacklist import Blacklist, is_dead_status
from .content import (
    audio_reason,
    drm_label,
    payload_kind,
    playlist_audio_only,
    playlist_drm,
    short_vod_reason,
    static_reason,
)
from .models import Candidate
from .names import ChannelDB, clean_name
from .resolution import SPEED_THRESHOLD_KBPS, bucket_from_size, from_text, threshold_for
from .settings import Settings
from .sources import classify_ipver, normalize_url, parse_m3u, parse_txt
from .speedtest import SpeedTester, TestResult, _Meter, _Pumped
from .videoprobe import analyze_stream, stream_kinds
from .writer import build_groups, pick_items, truncation_report, write_m3u, write_txt

DEMO = """主频道名|别名1|别名2|
央视频道,#genre#
CCTV1|CCTV-1综合|CCTV1综合|CCTV-1|
CCTV2|CCTV-2财经|CCTV2财经|CCTV-2|
卫视频道,#genre#
湖南卫视|湖南|
其它,#genre#
求索纪录|
"""

TXT = """央视频道,#genre#
CCTV1,http://1.1.1.1:8080/live/cctv1.m3u8#http://1.1.1.2/live/cctv1.m3u8
CCTV-1 综合 高清,http://1.1.1.3/live/cctv1.m3u8
卫视频道,#genre#
湖南卫视高清,http://2.2.2.2/live/hunan.m3u8
"""

M3U = """#EXTM3U x-tvg-url="http://epg.example.com/epg.xml"
#EXTINF:-1 tvg-name="CCTV2" tvg-logo="http://logo/cctv2.png" group-title="央视", CCTV2
http://3.3.3.3/live/cctv2.m3u8
#EXTINF:-1 group-title="港台",翡翠台
http://4.4.4.4/live/jade.m3u8
"""


def _check(cond: bool, msg: str) -> None:
    if not cond:
        raise AssertionError(msg)
    print(f"  [OK] {msg}")


def _ramp(
    warm_kbps: float, steady_kbps: float, warm_s: float, steady_s: float, t0: float = 1000.0
) -> _Pumped:
    """造一段下行采样：前 warm_s 秒从 0 线性爬到 warm_kbps（模拟 TCP 慢启动），之后稳定。"""
    t = t0
    n = 0
    marks: list[tuple[float, int]] = []
    step = 0.1
    count = max(int(round(warm_s / step)), 1)
    for i in range(1, count + 1):
        t += step
        n += int(warm_kbps * i / count * 1024 * step)
        marks.append((t, n))
    for _ in range(max(int(round(steady_s / step)), 1)):
        t += step
        n += int(steady_kbps * 1024 * step)
        marks.append((t, n))
    return _Pumped(buf=b"", total=n, t_first=marks[0][0], t_last=t, marks=marks)


def run_selftest() -> int:
    steps = 0

    print("[1/12] demo.txt 别名校正与兜底分组")
    db = ChannelDB()
    db.feed(DEMO)
    _check(db.match("CCTV-1 综合 高清") is not None, "CCTV-1 综合 高清 命中别名")
    _check(db.match("CCTV-1 综合 高清").name == "CCTV1", "别名统一成主名 CCTV1")
    _check(db.match("cctv1超清").group == "央视频道", "命中后归入模板分组")
    _check(db.match("湖南卫视高清").name == "湖南卫视", "画质后缀被剥离后仍能命中")
    _check(db.match("完全不存在的台") is None, "模板里没有的频道不会被误匹配")
    _check(db.default_group == "其它", "兜底分组沿用模板里的 其它")
    _check(db.group_for("央视") == db.default_group, "源于分组不再参与输出分组")
    _check(clean_name("CCTV1高清") == "CCTV1", "展示名去掉画质后缀")
    steps += 1

    print("[2/12] txt 解析")
    entries = parse_txt(TXT)
    _check(len(entries) == 4, f"共解析出 4 条地址（实际 {len(entries)}）")
    _check(entries[0].group == "央视频道", "继承 #genre# 分组")
    _check(entries[1].url == "http://1.1.1.2/live/cctv1.m3u8", "一个频道多地址按 # 拆分")
    steps += 1

    print("[3/12] m3u 解析")
    m3u_entries = parse_m3u(M3U)
    _check(len(m3u_entries) == 2, f"共解析出 2 条（实际 {len(m3u_entries)}）")
    _check(m3u_entries[0].name == "CCTV2", "EXTINF 名称解析正确（忽略属性里的逗号）")
    _check(m3u_entries[0].logo.endswith("cctv2.png"), "tvg-logo 解析正确")
    _check(m3u_entries[1].group == "港台", "group-title 解析正确")
    steps += 1

    print("[4/12] 地址清洗与协议族判定")
    _check(normalize_url("1.2.3.4:8080/a.m3u8") == "http://1.2.3.4:8080/a.m3u8", "缺失协议自动补 http://")
    _check(normalize_url("http://a.com/x.m3u8$User-Agent=1") == "http://a.com/x.m3u8", "去掉 $ 后缀参数")
    _check(normalize_url("token") == "", "碎片文本不会当成地址")
    _check(classify_ipver("http://[2408:8207:1234::1]:8080/live.m3u8") == "ipv6", "IPv6 字面量归入 ipv6")
    _check(classify_ipver("http://1.2.3.4:8080/live.m3u8") == "ipv4", "IPv4 归入 ipv4")
    steps += 1

    print("[5/12] 分辨率档位与阈值")
    _check(SPEED_THRESHOLD_KBPS["unknown"] == 1024, "unknown 兜底阈值 1024KB/s")
    _check(bucket_from_size(1920, 1080) == "1080p", "1920x1080 -> 1080p")
    _check(bucket_from_size(3840, 2160) == "4K", "3840x2160 -> 4K")
    _check(bucket_from_size(1280, 720) == "720p", "1280x720 -> 720p")
    _check(from_text("CCTV1超清") == "1080p", "名称带“超清”判为 1080p")
    _check(from_text("湖南卫视高清") == "720p", "名称带“高清”判为 720p")
    _check(from_text("北京卫视4K") == "4K", "名称带 4K 判为 4K")
    _check(from_text("CCTV1") == "", "无分辨率线索返回空")
    _check(threshold_for("4K") == 1900, "4K 阈值 1900KB/s")
    _check(threshold_for("720p", 300) == 300, "统一阈值可覆盖档位阈值")
    _check(is_dead_status(404) and is_dead_status(503), "4xx/5xx 视为失效")
    _check(not is_dead_status(429) and not is_dead_status(200), "429 与 200 不拉黑")
    steps += 1

    print("[6/12] 排序与文件输出")
    settings = Settings()
    cands = [
        Candidate(name="CCTV2", name_key="cctv2", group="央视频道", resolution="1080p",
                  threshold=465, url="http://3.3.3.3/cctv2.m3u8", ok=True, speed=800.0, ts="now"),
        Candidate(name="CCTV1", name_key="cctv1", group="央视频道", resolution="1080p",
                  threshold=465, url="http://1.1.1.1/cctv1.m3u8", ok=True, speed=600.0, ts="now"),
        Candidate(name="湖南卫视", name_key="湖南卫视", group="卫视频道", resolution="720p",
                  threshold=282, url="http://2.2.2.2/hunan.m3u8", ok=True, speed=350.0, ts="now"),
        Candidate(name="某未知台", name_key="某未知台", group="其它", resolution="unknown",
                  threshold=1024, url="http://5.5.5.5/xx.m3u8", ok=True, speed=1200.0, ts="now"),
    ]
    groups = build_groups(cands, db, settings)
    names = [ch["name"] for ch in groups["ipv4"][0][1]]
    _check(names == ["CCTV1", "CCTV2"], f"组内按 demo.txt 顺序排序（实际 {names}）")
    _check(groups["ipv4"][-1][0] == "其它", "未命中频道落到模板的兜底分组")

    with tempfile.TemporaryDirectory() as tmp:
        txt_path = Path(tmp) / "tv.txt"
        m3u_path = Path(tmp) / "tv.m3u"
        write_txt(txt_path, groups["ipv4"])
        write_m3u(m3u_path, groups["ipv4"], settings)
        txt = txt_path.read_text(encoding="utf-8")
        m3u = m3u_path.read_text(encoding="utf-8")
        _check(txt.startswith("央视频道,#genre#"), "txt 首行为分组标记")
        _check("某未知台,http://5.5.5.5/xx.m3u8" in txt, "未命中频道被输出到 其它")
        _check(m3u.startswith("#EXTM3U x-tvg-url="), "m3u 头部带 EPG 地址")
        _check(
            'tvg-logo="https://codeberg.org/ou-yang/TV/raw/branch/main/LOGO/CCTV1.png"' in m3u,
            "m3u 自动补台标地址",
        )
        _check('group-title="央视频道",CCTV1' in m3u, "m3u 分组与名称正确")
    steps += 1

    print("[7/12] 测速口径（稳态速度 / 码率基准）")
    # 模拟一条「前 1 秒慢启动爬升到 200KB/s，之后稳定跑 800KB/s」的源
    meter = _Meter()
    meter.feed(_ramp(200, 800, warm_s=1.0, steady_s=3.0))
    avg = meter.average_kbps(4.0)
    steady = meter.steady_kbps(4.0, warmup=1.0)
    _check(steady > avg * 1.2, f"剔掉慢启动后速度明显高于平均（均 {avg:.0f} → 稳 {steady:.0f}）")
    _check(abs(steady - 800) < 60, f"稳态速度回到真实水平附近（{steady:.0f}KB/s）")
    _check(meter.steady_kbps(4.0, warmup=0.0) == avg, "关闭剔除时退回全程平均速度")

    # 两个请求之间有 5 秒空档，末段突发不能被当成稳态（曾出现 稳态 2761 / 均速 314 的鬼数据）
    gap_meter = _Meter()
    gap_meter.feed(_ramp(200, 200, warm_s=0.1, steady_s=1.0))
    gap_meter.feed(_ramp(2000, 2000, warm_s=0.1, steady_s=0.5, t0=1006.0))
    gap_steady = gap_meter.steady_kbps(8.0, warmup=1.0)
    _check(
        gap_steady < 600,
        f"请求间空档计入时间，末段突发不会虚报稳态（{gap_steady:.0f}KB/s）",
    )

    tester = SpeedTester(Settings())
    r = TestResult(url="x", valid=True, speed_kbps=420, bitrate_kbps=300, resolution="unknown")
    tester._finalize(r, "unknown")
    _check(r.ok and abs(r.threshold - 315) < 1, f"按码率判据判定：300×1.05=315（{r.threshold:g}）")
    _check(r.basis.startswith("码率判据"), f"日志能看出用的是码率判据（{r.basis}）")
    _check(abs(r.bitrate_ratio - 1.4) < 0.01, f"同时算出速度/码率比值（{r.bitrate_ratio:.2f}）")

    # 用户口径的边界：刚好 1.05 倍算过，1.04 倍不算
    r_edge = TestResult(url="x", valid=True, speed_kbps=1050, bitrate_kbps=1000, resolution="1080p")
    tester._finalize(r_edge, "1080p")
    _check(r_edge.ok, "速度 = 码率×1.05 视为可播（留 5% 缓冲）")
    r_edge2 = TestResult(url="x", valid=True, speed_kbps=1000, bitrate_kbps=1000, resolution="1080p")
    tester._finalize(r_edge2, "1080p")
    _check(not r_edge2.ok, "速度只等于码率时不算达标")

    r2 = TestResult(url="x", valid=True, speed_kbps=500, bitrate_kbps=400, resolution="1080p")
    tester._finalize(r2, "1080p")
    _check(r2.threshold == 420 and r2.ok, "低码率 1080p 不再被 465 的档位阈值误杀（改按 400×1.05）")

    # 码率未知（直连 TS / 私有封装）时仍退回分辨率阈值表
    r_tab = TestResult(url="x", valid=True, speed_kbps=500, bitrate_kbps=0, resolution="1080p")
    tester._finalize(r_tab, "1080p")
    _check(r_tab.threshold == 465 and r_tab.ok, "码率算不出来时退回 1080p 阈值 465")

    # --with-table：回到「档位阈值 与 码率基准 取较宽松者」的旧口径
    s_table = Settings()
    s_table.bitrate_only = False
    r_old = TestResult(url="x", valid=True, speed_kbps=500, bitrate_kbps=1300, resolution="1080p")
    SpeedTester(s_table)._finalize(r_old, "1080p")
    _check(r_old.threshold == 465 and r_old.ok, "--with-table 时高码率源仍按 1080p 阈值 465 放行")

    r3 = TestResult(url="x", valid=True, speed_kbps=60, bitrate_kbps=30, resolution="unknown")
    tester._finalize(r3, "unknown")
    _check(
        not r3.ok and abs(r3.threshold - 1024 * 0.2) < 1,
        f"极低码率劣质源被「档位阈值×0.2」下限挡住（目标 {r3.threshold:.0f}）",
    )

    segs = SpeedTester._segments("#EXTM3U\n#EXTINF:9.0,\na.ts\n#EXTINF:6.5,\nb.ts\n",
                                 "http://h/x.m3u8")
    _check(len(segs) == 2 and segs[0][1] == 9.0, "EXTINF 时长被解析出来（用于算码率）")
    _check(segs[1][0] == "http://h/b.ts", "分片地址相对路径解析正确")

    # 测速必须落在列表末尾（直播边缘）：开头的分片是最老的，编码器停了它还在缓存里
    long_pl = "#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:100\n#EXT-X-TARGETDURATION:6\n" + "".join(
        f"#EXTINF:6.0,\nseg{i}.ts\n" for i in range(10)
    )
    long_segs = SpeedTester._segments(long_pl, "http://h/x.m3u8")
    plan = SpeedTester._edge_plan(long_segs, 4)
    _check(
        [url.rsplit("/", 1)[-1] for url, _d in plan] == ["seg6.ts", "seg7.ts", "seg8.ts", "seg9.ts"],
        "测速取列表末尾 4 片（直播边缘），不再取开头的陈年分片",
    )
    map_pl = '#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\n' + "".join(
        f"#EXTINF:6.0,\ns{i}.m4s\n" for i in range(6)
    )
    plan2 = SpeedTester._edge_plan(SpeedTester._segments(map_pl, "http://h/x.m3u8"), 2)
    _check(
        plan2[0][0].endswith("init.mp4") and plan2[0][1] == 0.0,
        "fMP4 的 EXT-X-MAP 初始化段始终跟着（丢了就探不出分辨率）",
    )
    _check(len(plan2) == 3, "初始化段不占分片名额")
    steps += 1

    print("[8/12] 黑名单计数口径")
    with tempfile.TemporaryDirectory() as tmp:
        bl = Blacklist(Path(tmp) / "bl.txt", ttl_days=7, threshold=3)
        # 同一台主机下 5 个频道同轮全挂，只能算 1 次失败
        for i in range(5):
            bl.record_fail(f"http://1.2.3.4:8080/live/ch{i}.m3u8", "HTTP 404")
        _check(bl.entries["1.2.3.4:8080"].count == 1, "同一轮同一主机只计一次失败")
        _check(not bl.is_bad("http://1.2.3.4:8080/live/x.m3u8"), "一轮失败不足以拉黑")
        for _ in range(2):
            bl._struck.clear()
            bl.record_fail("http://1.2.3.4:8080/live/x.m3u8", "HTTP 404")
        _check(bl.entries["1.2.3.4:8080"].count == 3, "跨轮继续失败才累加")
        _check(bl.is_bad("http://1.2.3.4:8080/live/x.m3u8"), "连续 3 轮失败才跳过")
        bl.record_ok("http://1.2.3.4:8080/live/x.m3u8")
        _check(not bl.is_bad("http://1.2.3.4:8080/live/x.m3u8"), "一次成功即解除")
    steps += 1

    print("[9/12] 临界分级与每频道截断")
    # 用户反馈的真实场景：码率 1098KB/s 的源，实测 672 / 峰值 760，实际能流畅播放
    tester_w = SpeedTester(Settings())
    rw = TestResult(
        url="x", valid=True, speed_kbps=672, speed_peak=760,
        bitrate_kbps=1098, resolution="unknown",
    )
    tester_w._finalize(rw, "unknown")
    _check(
        rw.threshold > 1100 and not rw.ok and rw.weak_ok,
        f"码率 1098 的源目标约 1153，达不到但不丢弃（目标 {rw.threshold:g}）",
    )

    rw2 = TestResult(url="x", valid=True, speed_kbps=280, speed_peak=300, resolution="unknown")
    tester_w._finalize(rw2, "unknown")
    _check(not rw2.weak_ok, "连临界线都不到的源仍然淘汰")

    s_off = Settings()
    s_off.weak_enabled = False
    rw3 = TestResult(url="x", valid=True, speed_kbps=672, speed_peak=760, resolution="unknown")
    SpeedTester(s_off)._finalize(rw3, "unknown")
    _check(not rw3.weak_ok, "--no-weak 时退回单一的硬阈值判定")

    # 峰值窗口：整段匀速 600KB/s 时，峰值不应明显偏离稳态
    meter_p = _Meter()
    meter_p.feed(_ramp(600, 600, warm_s=0.2, steady_s=4.0))
    peak = meter_p.peak_kbps(2.0)
    _check(abs(peak - 600) < 120, f"匀速源的峰值速度与稳态一致（{peak:.0f}KB/s）")

    # 排序与截断：达标源按速度降序占满 8 个名额，临界源/本地源不得挤占
    cap = Settings()
    batch: list[Candidate] = []
    for sp in (100.0, 250.0, 400.0, 550.0, 700.0, 850.0, 950.0, 1100.0):
        batch.append(
            Candidate(name="CCTV1", name_key="cctv1", group="央视频道", ok=True,
                      speed=sp, url=f"http://1.1.1.1/{int(sp)}.m3u8", ts="now")
        )
    batch.append(
        Candidate(name="CCTV1", name_key="cctv1", group="央视频道", weak=True,
                  speed=5000.0, url="http://9.9.9.9/weak.m3u8", ts="now")
    )
    batch.append(
        Candidate(name="CCTV1", name_key="cctv1", group="央视频道", local=True,
                  testable=False, url="http://8.8.8.8/local.m3u8")
    )
    g = build_groups(batch, db, cap)
    chan = next(ch for ch in g["ipv4"][0][1] if ch["key"] == "cctv1")
    speeds = [c.speed for c in chan["items"]]
    _check(len(chan["items"]) == cap.max_urls_per_channel, "每频道最多保留 8 个地址")
    _check(speeds == sorted(speeds, reverse=True), f"频道内按速度降序输出（{[int(s) for s in speeds]}）")
    _check(
        all(c.ok and not c.weak and not c.local for c in chan["items"]),
        "未测速的本地源与临界源都不挤占达标源的名额",
    )
    _check(speeds[0] == 1100.0, "最快的地址一定排在第一位")
    rep = truncation_report(batch, cap)
    _check(
        bool(rep) and any("CCTV1" in line for line in rep),
        "日志会说明某频道被配额截掉了多少地址",
    )
    _check(any("输出配额" in line for line in rep), "日志表头写明每频道的档位配额")
    steps += 1

    print("[10/12] 内容校验（DRM / 静止画面 / 点播短片）")
    _check(payload_kind(b"\x47\x40\x00\x10" + b"\x00" * 400) == "ts", "TS 载荷识别正确")
    arc = b"ARCVIDEO-PROTECTED" + bytes(range(256)) * 40
    _check(payload_kind(arc) == "encrypted", "私有加密头被判为加密载荷")
    _check("ARCVIDEO" in drm_label(arc), f"能说出是哪家的 DRM（{drm_label(arc)}）")
    _check(drm_label(b"\x47\x00\x00\x10" + b"\x00" * 400) == "", "正常 TS 不会被误判成 DRM")

    lock = '#EXTM3U\n#EXT-X-KEY:METHOD=SAMPLE-AES,URI="skd://x"\n#EXTINF:6,\na.ts\n'
    _check("SAMPLE-AES" in playlist_drm(lock), "SAMPLE-AES 加密列表被拦下")
    _check(playlist_drm("#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI=\"k\"\n") == "",
           "AES-128 是标准可播加密，不拦")

    radio = "#EXTM3U\n#EXTINF:10.0,\na.aac\n#EXTINF:10.0,\nb.aac\n"
    _check(bool(playlist_audio_only(radio)), "分片全是 .aac 的 HLS 被识别为纯音频")
    _check(playlist_audio_only("#EXTM3U\n#EXTINF:10,\na.ts\n") == "", "普通 TS 分片不会被当成音频")
    master = '#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000\naudio.m3u8\n'
    _check(playlist_audio_only(master) == "", "主播放列表不按扩展名判断")
    _check("AAC" in audio_reason("adts"), "ADTS 裸流被判为纯音频")
    _check(bool(audio_reason("mpeg-audio")), "MP3 裸流被判为纯音频")
    _check(audio_reason("ts", 1, 2) == "", "PMT 里有视频流时不做纯音频判定")
    _check("音频流" in audio_reason("ts", 0, 3, video_frames=0), "PMT 里只有音频流被判为纯音频")
    _check(
        audio_reason("ts", 0, 3, video_frames=30) == "",
        "PMT 里没视频条目、但码流有视频帧（0x06 私有封装）时不判纯音频",
    )
    _check(
        bool(audio_reason("ts", 1, 1, video_frames=0)),
        "PMT 声明了视频 PID 但一个视频帧都没有 -> 纯音频",
    )
    _check(
        audio_reason("ts", 1, 1, video_frames=0, has_video_sps=True) == "",
        "能解出 SPS 就说明有画面，不判纯音频",
    )
    _check(audio_reason("ts", -1, -1) == "", "PMT 解析不出来时不做音频判定")
    _check(audio_reason("flv", data=b"FLV\x01\x01\x00\x00\x00\x09") != "",
           "FLV 头标了音频没标视频 -> 纯音频")
    _check(audio_reason("flv", data=b"FLV\x01\x05\x00\x00\x00\x09") == "",
           "FLV 头同时标了音视频 -> 正常")

    vod = "#EXTM3U\n" + "#EXTINF:16.666667,\na.ts\n" * 8 + "#EXT-X-ENDLIST\n"
    _check(bool(short_vod_reason(vod, 600)), "带 ENDLIST 的短列表被识别为点播短片")
    _check(short_vod_reason("#EXTM3U\n#EXTINF:3,\na.ts\n" * 20, 600) == "",
           "没有 ENDLIST 的直播列表不会误判")
    rolled = "#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:1794709948\n" + "#EXTINF:3,\na.ts\n" * 10 + "#EXT-X-ENDLIST\n"
    _check(short_vod_reason(rolled, 600) == "",
           "直播列表误带 ENDLIST（序列号已滚动）不被误判为短片")
    _check(short_vod_reason(vod, 0) == "", "--min-live 0 关闭时长限制")

    # 造一段 TS：静止画面每帧只有一百多字节，正常视频每帧几 KB（长帧要跨多个 TS 包）
    def _ts(frames: list[int]) -> bytes:
        out = bytearray()
        for i, size in enumerate(frames):
            pts = 90000 + i * 3000
            p = bytes([
                0x21 | ((pts >> 29) & 0x0E),
                (pts >> 22) & 0xFF,
                0x01 | ((pts >> 14) & 0xFE),
                (pts >> 7) & 0xFF,
                0x01 | ((pts << 1) & 0xFE),
            ])
            body = bytes([size & 0xFF]) * size
            pes = b"\x00\x00\x01\xe0" + len(body).to_bytes(2, "big") + b"\x80\x80\x05" + p + body
            for k in range(0, len(pes), 184):
                chunk = pes[k: k + 184].ljust(184, b"\xff")
                pusi = 0x40 if k == 0 else 0x00
                out += bytes([0x47, pusi | 0x01, 0x00, 0x10]) + chunk
        return bytes(out)

    still = analyze_stream(_ts([140] * 60))
    _check(still.static, f"全为小帧的码流判为静止画面（中位 {still.median_frame}B）")
    _check("静止画面" in static_reason(still), "拒绝原因里写明静止画面")

    live = analyze_stream(_ts([9000] * 60))
    _check(not live.static, f"正常帧大小的码流不会被误判（中位 {live.median_frame}B）")
    _check(static_reason(live) == "", "正常码流不产生拒绝原因")
    steps += 1

    print("[11/12] 档位配额与纯音频剔除")
    quota = Settings()

    def _mk(resolution: str, speed: float, tag: str) -> Candidate:
        return Candidate(
            name="CCTV1", name_key="cctv1", group="央视频道", resolution=resolution,
            ok=True, speed=speed, url=f"http://a/{tag}.m3u8", ts="now",
        )

    mixed = [_mk("1080p", sp, f"1080-{i}") for i, sp in enumerate((900.0, 800.0, 700.0, 600.0, 500.0, 400.0))]
    mixed += [_mk("720p", sp, f"720-{i}") for i, sp in enumerate((950.0, 850.0, 750.0, 650.0, 550.0, 450.0))]
    picked = pick_items(mixed, quota)
    _check(len(picked) == 8, f"每频道共 8 个地址（实际 {len(picked)}）")
    _check(
        [c.resolution for c in picked] == ["1080p"] * 4 + ["720p"] * 4,
        "先写 4 个 1080p，再用 4 个 720p 补满",
    )
    _check(
        picked[0].speed == 900.0 and picked[4].speed == 950.0,
        "档位优先于速度：再快的 720p 也排在 1080p 之后",
    )

    scarce = [_mk("1080p", 300.0, "a"), _mk("1080p", 200.0, "b")]
    scarce += [_mk("720p", 900.0 - i * 10, f"s{i}") for i in range(10)]
    picked2 = pick_items(scarce, quota)
    _check(len(picked2) == 8, "1080p 只有 2 个时用 720p 补满 8 个")
    _check(
        sum(1 for c in picked2 if c.resolution == "1080p") == 2,
        "补位不会把 1080p 漏掉",
    )
    _check([c.resolution for c in picked2[:2]] == ["1080p"] * 2, "补进来的 720p 排在后面")

    only_hd = [_mk("1080p", 900.0 - i * 10, f"o{i}") for i in range(8)]
    _check(len(pick_items(only_hd, quota)) == 8, "没有 720p 时多余的 1080p 照样补满")

    strict_q = Settings()
    strict_q.tier_fill = False
    strict_batch = [_mk("1080p", 900.0 - i, f"x{i}") for i in range(6)]
    strict_batch += [_mk("720p", 800.0 - i, f"y{i}") for i in range(2)]
    _check(len(pick_items(strict_batch, strict_q)) == 6, "--no-tier-fill 时严格按 4+2 输出")

    # 同源去重：域名与 IP 指向同一台机器的两个地址，只能占一个名额
    twin = [
        Candidate(name="CCTV1", name_key="cctv1", group="央视频道", resolution="1080p",
                  ok=True, speed=2200.0, url="http://sagrad.org:8181/cctv1.m3u8",
                  host_key="204.12.221.218:8181", ts="now"),
        Candidate(name="CCTV1", name_key="cctv1", group="央视频道", resolution="1080p",
                  ok=True, speed=2100.0, url="http://204.12.221.218:8181/cctv1.m3u8",
                  host_key="204.12.221.218:8181", ts="now"),
    ]
    twin += [
        Candidate(name="CCTV1", name_key="cctv1", group="央视频道", resolution="1080p",
                  ok=True, speed=1000.0, url="http://b/other.m3u8",
                  host_key="1.2.3.4:80", ts="now"),
    ]
    twin += [_mk("720p", 500.0 - i, f"t{i}") for i in range(2)]
    merged = pick_items(twin, quota)
    _check(len(merged) == 4, f"同机两个地址只算一个（实际输出 {len(merged)} 个）")
    _check(
        sum(1 for c in merged if c.host_key == "204.12.221.218:8181") == 1,
        "同一台机器只保留一条",
    )
    _check(
        any(c.speed == 2200.0 for c in merged) and not any(c.speed == 2100.0 for c in merged),
        "同机合并保留 2200KB/s，丢掉 2100KB/s",
    )

    # 同主机不同端口是两条不同的源，不能被当成重复
    ports = [_mk("1080p", 900.0, "p1"), _mk("1080p", 800.0, "p2")]
    ports[0].host_key, ports[1].host_key = "112.85.93.3:7788", "112.85.93.3:9981"
    _check(len(pick_items(ports, quota)) == 2, "同主机不同端口不合并")

    # TS 层：PMT 里只有音频 stream_type 时，必须能解析出来
    def _psi(pid: int, table_id: int, body: bytes) -> bytes:
        size = len(body)
        sec = bytes([table_id, 0xB0 | ((size >> 8) & 0x0F), size & 0xFF]) + body
        payload = b"\x00" + sec            # pointer_field = 0
        return bytes([0x47, 0x40 | (pid >> 8), pid & 0xFF, 0x10]) + payload.ljust(184, b"\xff")

    def _pat(pmt_pid: int) -> bytes:
        body = b"\x00\x01\xc1\x00\x00" + bytes([0x00, 0x01, 0xE0 | (pmt_pid >> 8), pmt_pid & 0xFF])
        return _psi(0, 0x00, body + b"\x00\x00\x00\x00")

    def _pmt(stream_types: list[int]) -> bytes:
        body = bytearray(b"\x00\x01\xc1\x00\x00\x01\x00\xf0\x00")
        for i, st in enumerate(stream_types):
            epid = 0x100 + i
            body += bytes([st, 0xE0 | (epid >> 8), epid & 0xFF, 0xF0, 0x00])
        return _psi(0x1000, 0x02, bytes(body) + b"\x00\x00\x00\x00")

    pad = bytes([0x47, 0x01, 0x00, 0x10]) + b"\xff" * 184
    ts_video = _pat(0x1000) + _pmt([0x1B, 0x0F, 0x03]) + pad * 8
    ts_radio = _pat(0x1000) + _pmt([0x0F, 0x03]) + pad * 8
    _check(stream_kinds(ts_video) == (1, 2), f"视频流的 PMT 解析出 1 视频/2 音频（{stream_kinds(ts_video)}）")
    _check(stream_kinds(ts_radio) == (0, 2), f"电台的 PMT 解析出 0 视频/2 音频（{stream_kinds(ts_radio)}）")
    _check(audio_reason("ts", *stream_kinds(ts_radio), video_frames=0) != "", "电台 TS 被判为纯音频")
    _check(
        audio_reason("ts", *stream_kinds(ts_video), video_frames=30) == "",
        "视频 TS 不会误判",
    )

    # 纯音频在测速路径里必须被拦下（否则电台会混进频道列表）
    tester_a = SpeedTester(Settings())
    meter_a = _Meter()
    meter_a.feed(_ramp(600, 600, warm_s=0.2, steady_s=3.0))
    res_audio = tester_a._measure(
        "x", meter_a, time.monotonic() - 3.2, "", 200, b"\xff\xf1" + b"\x50" * 512
    )
    _check(res_audio.reject_kind == "audio", "ADTS 载荷在测速路径里被判为纯音频")
    _check(not res_audio.valid, "纯音频源不进入可用列表")
    res_video = tester_a._measure("x", meter_a, time.monotonic() - 3.2, "", 200, _ts([9000] * 60))
    _check(res_video.reject_kind == "" and res_video.valid, "正常视频流不会被误判为纯音频")
    _check(abs(res_video.speed_window - 3.0) < 0.4, f"日志能拿到测速窗口（{res_video.speed_window:.2f}s）")

    # 伪直播：相邻分片内容完全一致 = 把同一段视频反复切片
    res_loop = tester_a._measure(
        "x", meter_a, time.monotonic() - 3.2, "", 200, _ts([9000] * 60), loop=True
    )
    _check(res_loop.reject_kind == "loop", "相邻分片内容完全相同的源被判为伪直播")
    steps += 1

    print("[12/12] 直播活性复核（时间戳 / 推进 / 边缘分片）")
    from .content import playlist_end_time, playlist_signature, playlist_target_duration, stale_reason

    now = time.time()

    def _pl(seq: int, start_idx: int, count: int = 5, dur: float = 6.0, pdt: str = "") -> str:
        head = f"#EXTM3U\n#EXT-X-TARGETDURATION:{dur:g}\n#EXT-X-MEDIA-SEQUENCE:{seq}\n"
        if pdt:
            head += f"#EXT-X-PROGRAM-DATE-TIME:{pdt}\n"
        return head + "".join(f"#EXTINF:{dur:g},\ns{start_idx + i}.ts\n" for i in range(count))

    def _iso(ts: float) -> str:
        return time.strftime("%Y-%m-%dT%H:%M:%S.000+00:00", time.gmtime(ts))

    live_pl = _pl(100, 0, pdt=_iso(now - 5))
    _check(abs((playlist_end_time(live_pl) or 0) - (now - 5 + 30)) < 2,
           "列表结束时刻 = 时间戳 + 其后的 EXTINF 之和")
    _check(stale_reason(live_pl, now, 180) == "", "新鲜列表不判停更")
    frozen_pl = _pl(100, 0, pdt=_iso(now - 3600))
    _check(bool(stale_reason(frozen_pl, now, 180)), "落后 1 小时的列表判为停更")
    _check(stale_reason(_pl(1, 0, pdt=_iso(0)), now, 180) == "",
           "时间戳写成 1970 的（元数据不可信）不据此判死")
    _check(playlist_target_duration(live_pl) == 6.0, "TARGETDURATION 解析正确")
    _check(playlist_signature(live_pl) != playlist_signature(_pl(101, 1)),
           "列表推进后指纹变化")

    class _FakeLive(SpeedTester):
        """把网络层换成固定应答，验证三种判死的逻辑（含不误杀的情形）。"""

        def __init__(self, first: str, second: str | None = None,
                     edge: tuple[int, int] = (200, 4096), served: float = 0.0):
            super().__init__(Settings())
            self._first, self._second = first, second
            self._edge = edge
            self._served = served or now
            self._calls = 0
            self.slept = 0.0

        def _live_playlist(self, url, headers, verify):
            self._calls += 1
            if self._calls == 1 or self._second is None:
                text = self._first
            else:
                text = self._second
            return text, "http://h/live.m3u8", 200, self._served

        def _peek(self, url, headers, verify, limit):
            return self._edge

        def _sleep(self, seconds):
            self.slept += seconds

    fake = _FakeLive(live_pl, _pl(101, 1, pdt=_iso(now - 5)))
    chk = fake.check_live("http://h/live.m3u8")
    _check(chk.status == "live" and chk.advanced, f"列表在推进 -> 直播正常（{chk.status}）")
    _check(fake.slept >= 6.0, f"按分片时长等一轮再比对（等了 {fake.slept:.1f}s）")

    same = _FakeLive(live_pl, live_pl)
    chk_same = same.check_live("http://h/live.m3u8")
    _check(chk_same.bad and chk_same.kind == "stale", f"列表冻结 -> 判停更（{chk_same.reason}）")

    stale_fake = _FakeLive(frozen_pl, frozen_pl)
    chk_stale = stale_fake.check_live("http://h/live.m3u8")
    _check(chk_stale.status == "frozen", "时间戳落后 1 小时 -> 不等推进直接判停更")
    _check(stale_fake.slept == 0.0, "时间戳判死后不再白等一轮")

    edge_fake = _FakeLive(live_pl, _pl(101, 1, pdt=_iso(now - 5)), edge=(404, 0))
    chk_edge = edge_fake.check_live("http://h/live.m3u8")
    _check(chk_edge.status == "edge" and chk_edge.kind == "edge",
           f"边缘分片 404 -> 判打开会卡住（{chk_edge.reason}）")

    vod_pl = _pl(0, 0, count=3, dur=5.0) + "#EXT-X-ENDLIST\n"
    chk_vod = _FakeLive(vod_pl, vod_pl).check_live("http://h/live.m3u8")
    _check(chk_vod.status == "vod" and not chk_vod.bad, "点播列表不按停播处理（交给时长校验）")

    blank = _FakeLive("")
    _check(not blank.check_live("http://h/live.m3u8").bad, "复核拿不到列表时不判死（可能只是抖动）")

    # 分片 12s 的源等一轮太久，改跟「测速时那份列表」做跨阶段比对
    slow_pl = _pl(300, 0, count=3, dur=12.0)
    slow = _FakeLive(slow_pl, slow_pl)
    chk_slow = slow.check_live(
        "http://h/live.m3u8", since=now - 120, since_sig=playlist_signature(slow_pl)
    )
    _check(chk_slow.status == "frozen" and "一致" in chk_slow.reason,
           f"两分钟前的列表与现在完全一致 -> 判冻结（{chk_slow.reason}）")
    _check(slow.slept == 0.0, "分片太长的源不做等待，直接靠跨阶段比对")

    slow_prog = _FakeLive(slow_pl, slow_pl)
    chk_prog = slow_prog.check_live(
        "http://h/live.m3u8", since=now - 120,
        since_sig=playlist_signature(_pl(299, -1, count=3, dur=12.0)),
    )
    _check(chk_prog.status == "live", "指纹不同说明列表推进过，不判停播")

    slow_short = _FakeLive(slow_pl, slow_pl)
    chk_short = slow_short.check_live(
        "http://h/live.m3u8", since=now - 10, since_sig=playlist_signature(slow_pl)
    )
    _check(chk_short.status == "live", "相隔不足两个分片时长时，不据指纹判死（防缓存误杀）")
    steps += 1

    print(f"\n自检通过（{steps} 组用例全部正常）。")
    return 0