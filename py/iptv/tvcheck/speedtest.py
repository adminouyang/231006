# -*- coding: utf-8 -*-
"""测速模块：兼容 m3u8(HLS) / 直连 TS / FLV / MP4 等各类源，并按分辨率判定阈值。

为什么会出现「明明能流畅播放，却判为未达标」——四个叠加原因，这里逐个修正：

    1. 短窗口 + 慢启动
       TCP 从 0 爬到满速要 0.5~2s，1 秒窗口里算出来的平均速度只有稳态的一半左右。
       -> 记录「时间-累计字节」采样点，丢掉 warmup 那一段，只用稳态窗口算速度。

    2. 判定基准错位
       拿「人眼需要多少带宽」当门槛，但能不能播的定义是「下载速度 ≥ 流自身码率」。
       一个 480p 的源码率可能只有 300KB/s，却要求它跑 1024KB/s（unknown 档），必死。
       -> 从 #EXTINF 时长与分片字节算出真实码率，用 max(码率 × 冗余, 保底) 作为目标，
          并且只在与分辨率阈值取较宽松者，绝不收紧对已知高分辨率源的要求。

    3. 并发自己打满带宽
       96 个线程同时下载，每条只分到总带宽的零头。-> 临界源交给上层低并发重测。

    4. 单次测量无容错
       源本身在波动，一次不达标就淘汰。-> 同上，重测取最好成绩。
"""

from __future__ import annotations

import re
import threading
import time
import zlib
from dataclasses import dataclass, field
from email.utils import parsedate_to_datetime
from typing import Iterator
from urllib.parse import urljoin, urlparse

import requests
import urllib3
from requests.adapters import HTTPAdapter

from .content import (
    audio_reason,
    drm_label,
    payload_kind,
    playlist_audio_only,
    playlist_drm,
    has_media_sequence,
    playlist_end_time,
    playlist_signature,
    playlist_target_duration,
    short_vod_reason,
    stale_reason,
    static_reason,
)
from .resolution import UNKNOWN, bucket_from_size, threshold_for
from .settings import Settings
from .videoprobe import analyze_stream, probe_resolution, stream_kinds

urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

UA_LIST = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36",
    "okhttp/3.12.12",
    "VLC/3.0.20 LibVLC/3.0.20",
)

BASE_HEADERS = {"Accept": "*/*", "Accept-Encoding": "identity", "Connection": "keep-alive"}

PLAYLIST_TAG = b"#EXTM3U"

# 这些状态码属于临时抖动，允许换一套请求头重试
RETRY_STATUS = (403, 408, 425, 429, 500, 502, 503, 504)


@dataclass
class TestResult:
    url: str
    ok: bool = False          # 是否达到该源的判定目标
    valid: bool = False       # 是否拿到了可用的测速数据
    speed_kbps: float = 0.0   # 稳态速度（去掉慢启动），判定依据
    speed_avg: float = 0.0    # 全程平均速度，仅用于日志对照
    total_bytes: int = 0
    elapsed: float = 0.0
    reason: str = ""
    method: str = "HTTP测速"
    retry: bool = False
    status: int = 0           # 最近一次 HTTP 状态码，0 表示没拿到响应
    resolution: str = ""      # 解析出的档位
    threshold: float = 0.0    # 实际使用的判定目标 KB/s
    bitrate_kbps: float = 0.0  # 流自身码率 KB/s（实测优先，其次 BANDWIDTH 声明）
    basis: str = ""           # 判定依据：分辨率阈值 / 码率基准
    speed_peak: float = 0.0   # 最佳滑动窗口速度 KB/s
    speed_window: float = 0.0 # 实际测速窗口（首次到末次收到数据的时间跨度），标明是否只是突发采样
    weak_ok: bool = False     # 未达硬阈值但属于「临界可用」
    reject_kind: str = ""     # 内容不合格类型：drm / audio / static / vod / loop
    bitrate_ratio: float = 0.0  # 实测「速度 ÷ 流码率」，判定口径的核心指标
    live_sig: tuple = ()      # 测速时那份播放列表的指纹，复核时用来比对「有没有推进」
    live_at: float = 0.0      # 拿到那份列表的时间（time.time()）
    hops: int = 0             # 重定向跳数
    final_host: str = ""      # 重定向末端 host:port，和原地址不同就说明是「套娃中转」
    final_url: str = ""       # 重定向末端完整地址


@dataclass
class LiveCheck:
    """直播活性复核结果。"""

    status: str = "unknown"   # live / vod / frozen / edge / unknown
    reason: str = ""
    lag: float = 0.0          # 列表最后分片落后服务器时间的秒数
    advanced: bool = False    # 观察期内列表是否推进
    waited: float = 0.0       # 为观察推进实际等待的秒数

    @property
    def bad(self) -> bool:
        return self.status in ("frozen", "edge")

    @property
    def kind(self) -> str:
        return {"frozen": "stale", "edge": "edge"}.get(self.status, "")


@dataclass
class _Pumped:
    """一次连续读取的结果。"""

    buf: bytes = b""
    total: int = 0
    t_first: float = 0.0
    t_last: float = 0.0
    complete: bool = False                     # 是否读到了流末尾（而非被 limit 截断）
    marks: list[tuple[float, int]] = field(default_factory=list)  # (时间, 局部累计字节)


@dataclass
class _Fetched:
    """一个分片的抓取结果。"""

    n: int = 0
    status: int = 0
    tap: bytes = b""
    complete: bool = False
    size: int = 0        # Content-Length 声明的总长；0 表示未知


class _Meter:
    """累计下载字节与采样点，用于算「稳态吞吐」。

    多个响应（播放列表、各个分片）会依次 feed 进同一个 meter，
    采样点的累计字节要换算成全局值，这样跨分片也能正确剔除预热段。
    """

    __slots__ = ("nbytes", "first", "last", "marks")

    def __init__(self) -> None:
        self.nbytes = 0
        self.first = 0.0
        self.last = 0.0
        self.marks: list[tuple[float, int]] = []

    def feed(self, pumped: _Pumped) -> None:
        if pumped.total <= 0:
            return
        base = self.nbytes
        # 两次请求之间的空档（建连、等播放列表、切分片）必须体现为「这段时间没进数据」，
        # 否则最后一段的突发会被当成稳态速度（曾出现 稳态 2761KB/s / 均速 314KB/s 的鬼数据）。
        if self.marks and pumped.t_first > self.last + 0.05:
            self.marks.append((pumped.t_first, base))
        self.nbytes += pumped.total
        if self.first <= 0 or pumped.t_first < self.first:
            self.first = pumped.t_first
        if pumped.t_last > self.last:
            self.last = pumped.t_last
        cap = 4096
        for t, n in pumped.marks:
            if len(self.marks) >= cap:
                break
            self.marks.append((t, base + n))

    # -- 速度 ---------------------------------------------------------- #
    def average_kbps(self, elapsed: float) -> float:
        """全程吞吐：总字节 ÷ 实际耗时（含建连与空档），反映「多久能拿到这些数据」。"""
        span = max(elapsed, 0.001)
        return self.nbytes / 1024.0 / span

    def _bytes_at(self, t: float) -> float:
        """按线性插值求 t 时刻的累计字节。"""
        prev_t = 0.0
        prev_n = 0.0
        for mark_t, mark_n in self.marks:
            if mark_t >= t:
                if mark_t <= prev_t:
                    return float(mark_n)
                ratio = (t - prev_t) / (mark_t - prev_t)
                return prev_n + (mark_n - prev_n) * ratio
            prev_t, prev_n = mark_t, mark_n
        return float(self.nbytes)

    def steady_kbps(self, elapsed: float, warmup: float = 0.0) -> float:
        """丢掉前 warmup 秒的慢启动阶段，用剩余窗口算速度。

        切点按时间插值，不取「第一个晚于切点的采样点」——否则切点后面正好是
        一段空档时，窗口会被压缩成最后那一小段突发，速度直接虚高一个量级。
        """
        avg = self.average_kbps(elapsed)
        span = self.last - self.first
        if warmup <= 0 or span <= warmup * 1.4 or not self.marks:
            return avg

        cut = self.first + warmup
        base_n = self._bytes_at(cut)
        sspan = self.last - cut
        sbytes = self.nbytes - base_n
        if sspan < 0.5 or sbytes <= 0:
            # 稳态窗口太短，噪声大，宁可退回全程平均
            return avg
        return sbytes / 1024.0 / sspan

    def peak_kbps(self, window: float) -> float:
        """最佳滑动窗口速度：整段里任意 window 秒内最猛的那一段。

        跨境链路对单条源经常是「一段一段地给」，稳态平均会把这种源判死；
        播放器有缓冲，只要持续有窗口能跑满，实际就能连续播。
        这个值只用于「临界」判定，不参与硬阈值，避免把抖动的源算成高速源。
        """
        span = self.last - self.first
        if span <= 0 or not self.marks:
            return 0.0
        if span < window:
            return self.nbytes / 1024.0 / span
        best = 0.0
        left = 0
        for right, (tr, nr) in enumerate(self.marks):
            while tr - self.marks[left][0] > window:
                left += 1
            if right <= left:
                continue
            dt = tr - self.marks[left][0]
            if dt < window * 0.8:
                continue
            value = (nr - self.marks[left][1]) / 1024.0 / dt
            if value > best:
                best = value
        return best


class SpeedTester:
    def __init__(self, settings: Settings) -> None:
        self.s = settings
        self._local = threading.local()
        self._host_sem: dict[str, threading.Semaphore] = {}
        self._host_lock = threading.Lock()

    # ------------------------------------------------------------------ #
    # 基础设施
    # ------------------------------------------------------------------ #
    def _session(self) -> requests.Session:
        session = getattr(self._local, "session", None)
        if session is None:
            session = requests.Session()
            adapter = HTTPAdapter(pool_connections=8, pool_maxsize=16, max_retries=0)
            session.mount("http://", adapter)
            session.mount("https://", adapter)
            self._local.session = session
        return session

    def _sem(self, url: str) -> threading.Semaphore:
        key = urlparse(url).netloc.lower() or "unknown"
        with self._host_lock:
            sem = self._host_sem.get(key)
            if sem is None:
                sem = threading.Semaphore(self.s.per_host_workers)
                self._host_sem[key] = sem
            return sem

    def _plans(self, url: str) -> Iterator[tuple[dict, bool]]:
        """多套请求头/证书策略，覆盖需要 UA、防盗链、自签证书的源。"""
        origin = "{0.scheme}://{0.netloc}/".format(urlparse(url))
        yield ({**BASE_HEADERS, "User-Agent": UA_LIST[0]}, self.s.https_verify)
        yield ({**BASE_HEADERS, "User-Agent": UA_LIST[1]}, False)
        yield ({**BASE_HEADERS, "User-Agent": UA_LIST[0], "Referer": origin}, False)
        yield ({**BASE_HEADERS, "User-Agent": UA_LIST[2], "Referer": origin}, False)

    def test(self, url: str, fallback_resolution: str = UNKNOWN) -> TestResult:
        start = time.monotonic()
        result = TestResult(url=url, reason="未知错误")
        for headers, verify in self._plans(url):
            remaining = self.s.test_timeout - (time.monotonic() - start)
            if remaining <= 1.0:
                break
            try:
                with self._sem(url):
                    result = self._attempt(url, headers, verify, start, remaining)
            except requests.exceptions.SSLError:
                result = TestResult(
                    url=url, reason="SSL证书错误", retry=True, elapsed=time.monotonic() - start
                )
            except requests.exceptions.ConnectTimeout:
                result = TestResult(url=url, reason="连接超时", elapsed=time.monotonic() - start)
            except requests.exceptions.ReadTimeout:
                result = TestResult(url=url, reason="读取超时", elapsed=time.monotonic() - start)
            except requests.exceptions.ConnectionError:
                result = TestResult(
                    url=url, reason="连接失败", retry=True, elapsed=time.monotonic() - start
                )
            except requests.exceptions.RequestException as exc:
                result = TestResult(
                    url=url, reason=type(exc).__name__, elapsed=time.monotonic() - start
                )
            except Exception as exc:  # noqa: BLE001
                result = TestResult(
                    url=url, reason=f"异常:{type(exc).__name__}", elapsed=time.monotonic() - start
                )
            if result.valid or not result.retry:
                break

        if result.valid:
            self._finalize(result, fallback_resolution)
        result.elapsed = time.monotonic() - start
        return result

    def _finalize(self, result: TestResult, fallback_resolution: str) -> None:
        """决定判定目标。

        默认口径（bitrate_only）：
            目标 = max(流码率 × bitrate_ratio, 保底速度, 档位阈值 × 0.2)
        也就是「下载速度必须跑得比这个流本身吃得多一点」。分辨率阈值表不再参与——
        它只能回答「人眼要多少带宽」，回答不了「这条流能不能连续喂饱」，
        而且在境外机房里 1080p/465KB/s 会误杀码率只有 349KB/s 的真源。

        码率拿不到（直连 TS、私有封装、EXTINF 缺失）时退回分辨率阈值表；
        想两边都用（取较宽松者）用 --with-table 回到旧口径。
        """
        bucket = result.resolution or fallback_resolution or UNKNOWN
        result.resolution = bucket
        tabled = threshold_for(bucket, self.s.threshold_kbps)
        target = tabled
        basis = f"{bucket} 阈值"

        if self.s.threshold_kbps is None and result.bitrate_kbps > 0:
            if self.s.bitrate_only:
                need = max(
                    result.bitrate_kbps * self.s.bitrate_ratio,
                    self.s.min_floor_kbps,
                    tabled * self.s.bitrate_min_ratio,
                )
                target = need
                basis = f"码率判据 {result.bitrate_kbps:.0f}×{self.s.bitrate_ratio:g}"
            elif self.s.bitrate_aware:
                need = max(
                    result.bitrate_kbps * self.s.bitrate_margin,
                    self.s.min_floor_kbps,
                    tabled * self.s.bitrate_min_ratio,
                )
                if self.s.bitrate_strict:
                    target = need
                    basis = f"码率基准 {result.bitrate_kbps:.0f}×{self.s.bitrate_margin:g}"
                elif need < tabled:
                    target = need
                    basis = f"码率基准 {result.bitrate_kbps:.0f}×{self.s.bitrate_margin:g}"
                else:
                    basis = f"{bucket} 阈值（码率 {result.bitrate_kbps:.0f}）"

        result.threshold = target
        result.basis = basis
        if result.bitrate_kbps > 0 and result.speed_kbps > 0:
            result.bitrate_ratio = result.speed_kbps / result.bitrate_kbps
        result.ok = result.speed_kbps >= target
        result.weak_ok = False
        if result.ok:
            result.reason = ""
            return

        short = f"速度 {result.speed_kbps:.2f}KB/s 低于 {basis} 的 {target:g}KB/s"
        best = max(result.speed_kbps, result.speed_peak)
        weak_floor = max(target * self.s.weak_ratio, self.s.min_floor_kbps)
        if self.s.weak_enabled and best >= weak_floor:
            # 检测机到源的链路常常只有用户家宽的一个零头，
            # 达不到硬阈值不等于播不了，因此降级为「临界」而非直接丢弃。
            result.weak_ok = True
            result.reason = (
                f"{short}，峰值 {best:.2f}KB/s 已达 {best / target:.0%}（临界线 "
                f"{weak_floor:g}KB/s），列为临界源"
            )
        else:
            result.reason = short

    # ------------------------------------------------------------------ #
    # 直播活性复核（速度达标 ≠ 还在直播）
    # ------------------------------------------------------------------ #
    def check_live(
        self, url: str, since: float = 0.0, since_sig: tuple = ()
    ) -> LiveCheck:
        """复核一个已达标/临界的源是否还在直播。

        四把尺子，任何一把不过就判死（但只有明确的证据才判，网络抖动一律放行）：
            1. 时间戳：播放列表里最后一个分片的结束时刻（EXT-X-PROGRAM-DATE-TIME
               + 其后的 EXTINF）比服务器时间落后好几分钟 -> 编码器早就停了；
            2. 推进：隔一个分片时长再拉一次列表，内容一字未变 -> 直播已经冻结；
            3. 跨阶段比对：测速时拿到的那份列表（since/since_sig）与现在这份完全一致，
               且相隔已超过两个分片时长 -> 冻结（分片 10s 的源不必再等一轮就有结论）；
            4. 边缘：列表最新那个分片取不到（404 / 0 字节）-> 打开就停。
        """
        headers: dict = {}
        verify = self.s.https_verify
        text = base = ""
        status = 0
        served = 0.0
        for plan_headers, plan_verify in self._plans(url):
            headers, verify = plan_headers, plan_verify
            text, base, status, served = self._live_playlist(url, headers, verify)
            if text:
                break
        if not text:
            # 复核没拿到列表，不能当成「已停播」——首轮已经证明分片下得动
            reason = f"复核未取到列表（HTTP {status}）" if status >= 400 else ""
            return LiveCheck(status="unknown", reason=reason)

        if "#EXT-X-STREAM-INF" in text:
            for _bw, variant, _bucket in self._variants(text, base)[: self.s.max_variants]:
                sub, sub_base, sub_status, sub_served = self._live_playlist(
                    variant, headers, verify
                )
                if sub and "#EXTINF" in sub:
                    text, base, status = sub, sub_base, sub_status
                    served = served or sub_served
                    break
            else:
                return LiveCheck(status="unknown", reason="清晰度列表无可用变体")

        if self.s.min_live_seconds > 0 and short_vod_reason(text, self.s.min_live_seconds):
            return LiveCheck(status="vod")

        now = served or time.time()
        end = playlist_end_time(text)
        lag = now - end if end else 0.0
        stale = stale_reason(text, now, self.s.live_stale_seconds, self.s.live_stale_max)
        if stale:
            return LiveCheck(status="frozen", reason=stale, lag=lag)

        target = playlist_target_duration(text)
        advanced = False
        waited = 0.0
        # 分片太长（10s 一类的源站）就不等推进了，等一轮要十几秒，靠时间戳判
        if (
            "#EXT-X-ENDLIST" not in text
            and 0 < target <= self.s.live_wait_max
            and has_media_sequence(text)
        ):
            waited = max(target * 1.15, 3.0)
            signature = playlist_signature(text)
            self._sleep(waited)
            fresh, fresh_base, _fresh_status, _fresh_served = self._live_playlist(
                base, headers, verify
            )
            if fresh and "#EXT-X-STREAM-INF" not in fresh:
                if playlist_signature(fresh) == signature:
                    return LiveCheck(
                        status="frozen",
                        reason=f"播放列表 {waited:.0f}s 内没有任何推进（直播已冻结）",
                        lag=lag,
                        waited=waited,
                    )
                text, base, advanced = fresh, fresh_base, True

        # 没等到推进（分片太长 / 带 ENDLIST）时，用「测速时那份列表」做跨阶段比对：
        # 相隔已经超过两个分片时长还一字未变，说明列表根本没在滚动。
        if (
            not advanced
            and waited <= 0
            and since > 0
            and since_sig
            and "#EXT-X-ENDLIST" not in text
            and has_media_sequence(text)
        ):
            gap = time.time() - since
            if gap >= max(target * 2, 20.0) and playlist_signature(text) == tuple(since_sig):
                return LiveCheck(
                    status="frozen",
                    reason=(
                        f"播放列表与 {gap / 60:.1f} 分钟前的完全一致"
                        "（MEDIA-SEQUENCE 未变），直播已冻结"
                    ),
                    lag=lag,
                )

        segments = [item for item in self._segments(text, base) if item[1] > 0]
        if segments:
            edge = segments[-1][0]
            edge_status, size = self._peek(edge, headers, verify, 64 * 1024)
            if edge_status >= 400 and urlparse(base).query and "?" not in edge:
                # 部分源要求分片继承播放列表的 token
                edge_status, size = self._peek(
                    f"{edge}?{urlparse(base).query}", headers, verify, 64 * 1024
                )
            if edge_status >= 400:
                return LiveCheck(
                    status="edge",
                    reason=f"直播边缘分片取不到（HTTP {edge_status}），打开会卡住",
                    lag=lag,
                    advanced=advanced,
                    waited=waited,
                )
            if edge_status and size <= 0:
                return LiveCheck(
                    status="edge",
                    reason="直播边缘分片为空（HTTP 200 但 0 字节）",
                    lag=lag,
                    advanced=advanced,
                    waited=waited,
                )
        return LiveCheck(status="live", lag=lag, advanced=advanced, waited=waited)

    def _live_playlist(
        self, url: str, headers: dict, verify: bool
    ) -> tuple[str, str, int, float]:
        """复核用的一次播放列表读取：返回 (文本, 最终地址, 状态码, 服务器时间)。

        no-cache 是必需的：列表命中 CDN 缓存会「一字未变」，看起来像停播。
        """
        cache_headers = {**headers, "Cache-Control": "no-cache", "Pragma": "no-cache"}
        status = 0
        served = 0.0
        try:
            with self._sem(url):
                with self._session().get(
                    url,
                    headers=cache_headers,
                    stream=True,
                    verify=verify,
                    timeout=(self.s.connect_timeout, self.s.read_timeout),
                    allow_redirects=True,
                ) as resp:
                    status = resp.status_code
                    served = self._server_time(resp)
                    if status >= 400:
                        return "", url, status, served
                    pumped = self._pump(
                        resp,
                        time.monotonic() + self.s.read_timeout * 2,
                        self.s.playlist_max_bytes,
                        keep=self.s.playlist_max_bytes,
                    )
                    if not pumped.buf.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(PLAYLIST_TAG):
                        return "", resp.url or url, status, served
                    text = pumped.buf.decode("utf-8", "ignore").lstrip("\ufeff")
                    return text, resp.url or url, status, served
        except Exception:  # noqa: BLE001 - 复核失败按未知处理，不判死
            return "", url, status, served

    @staticmethod
    def _sleep(seconds: float) -> None:
        """观察列表推进时的等待（自检里被替换掉，免得跑一轮要等十几秒）。"""
        time.sleep(seconds)

    @staticmethod
    def _server_time(resp: requests.Response) -> float:
        """取响应 Date 头（服务器时间），比本机时钟更接近源站视角。"""
        raw = resp.headers.get("Date")
        if not raw:
            return 0.0
        try:
            return parsedate_to_datetime(raw).timestamp()
        except (TypeError, ValueError):
            return 0.0

    def _peek(self, url: str, headers: dict, verify: bool, limit: int) -> tuple[int, int]:
        """只读开头一点字节，确认分片真的取得回来。返回 (状态码, 字节数)。"""
        cache_headers = {**headers, "Cache-Control": "no-cache"}
        try:
            with self._sem(url):
                with self._session().get(
                    url,
                    headers=cache_headers,
                    stream=True,
                    verify=verify,
                    timeout=(self.s.connect_timeout, self.s.read_timeout),
                    allow_redirects=True,
                ) as resp:
                    status = resp.status_code
                    if status >= 400:
                        return status, 0
                    got = 0
                    for chunk in resp.iter_content(chunk_size=16384):
                        if not chunk:
                            continue
                        got += len(chunk)
                        if got >= limit:
                            break
                    return status, got
        except Exception:  # noqa: BLE001 - 取不到不代表源已死
            return 0, 0

    # ------------------------------------------------------------------ #
    # 单次请求
    # ------------------------------------------------------------------ #
    def _attempt(
        self, url: str, headers: dict, verify: bool, start: float, budget: float
    ) -> TestResult:
        deadline = start + budget
        timeout = (min(self.s.connect_timeout, budget), min(self.s.read_timeout, budget))
        resp = self._session().get(
            url,
            headers=headers,
            stream=True,
            verify=verify,
            timeout=timeout,
            allow_redirects=True,
        )
        status = 0
        meter = _Meter()
        # 记下重定向链：一头是「套娃中转」（301→阿里云→302→境外:82），
        # 另一头是 CDN 调度。哪怕本机测得飞快，跳数多、末端换机房都值得在日志里留证。
        hops = len(resp.history)
        final_host = urlparse(resp.url or url).netloc
        final_url = resp.url if hops else ""
        try:
            status = resp.status_code
            if status >= 400:
                return TestResult(
                    url=url,
                    reason=f"HTTP {status}",
                    elapsed=time.monotonic() - start,
                    retry=status in RETRY_STATUS,
                    status=status,
                )

            head = self._pump(resp, deadline, 16 * 1024, keep=16 * 1024)
            meter.feed(head)

            if not head.buf:
                return TestResult(
                    url=url, reason="无响应数据", elapsed=time.monotonic() - start, status=status
                )

            if head.buf.lstrip(b"\xef\xbb\xbf \t\r\n").startswith(PLAYLIST_TAG):
                result = self._test_playlist(
                    url, resp.url, head, resp, meter, headers, verify, start, deadline, status
                )
                result.hops, result.final_host, result.final_url = hops, final_host, final_url
                return result

            if self._is_error_body(head.buf):
                return TestResult(
                    url=url,
                    reason="返回网页/错误内容",
                    elapsed=time.monotonic() - start,
                    total_bytes=meter.nbytes,
                    status=status,
                )

            # 直连流（ts / flv / mp4 / mp3 …），继续读到上限
            remain = self.s.max_bytes - meter.nbytes
            probe = head.buf
            if remain > 0:
                tap = self._pump(
                    resp,
                    deadline,
                    remain,
                    keep=1024 * 1024,  # 直连流/组播常是长 GOP，多留一点才可能碰到关键帧里的 SPS
                    soft_bytes=self.s.soft_bytes,
                    soft_window=self.s.soft_window,
                )
                meter.feed(tap)
                probe = head.buf + tap.buf
        finally:
            resp.close()

        result = self._measure(url, meter, start, "", status, probe)
        result.hops, result.final_host, result.final_url = hops, final_host, final_url
        return result

    # ------------------------------------------------------------------ #
    # HLS
    # ------------------------------------------------------------------ #
    def _test_playlist(
        self,
        url: str,
        final_url: str,
        head: _Pumped,
        resp: requests.Response,
        meter: _Meter,
        headers: dict,
        verify: bool,
        start: float,
        deadline: float,
        status: int,
    ) -> TestResult:
        # 首包不足 16KB 且已读到流末尾，基本可判定整份播放列表已读完，避免服务端不关连接时白等
        remain = 0 if head.complete else max(self.s.playlist_max_bytes - len(head.buf), 0)
        rest = b""
        if remain:
            tail = self._pump(resp, deadline, remain, keep=remain)
            meter.feed(tail)
            rest = tail.buf

        base = final_url or url
        playlist = (head.buf + rest).decode("utf-8", "ignore").lstrip("\ufeff")

        resolution = ""
        declared_bps = 0
        if "#EXT-X-STREAM-INF" in playlist:
            for bandwidth, variant, bucket in self._variants(playlist, base)[: self.s.max_variants]:
                sub, sub_status = self._fetch_text(variant, headers, verify, deadline, meter)
                if sub and "#EXTINF" in sub:
                    playlist, base, resolution = sub, variant, bucket
                    declared_bps = bandwidth
                    break
                status = sub_status or status
            else:
                return TestResult(
                    url=url,
                    reason="清晰度列表无效",
                    elapsed=time.monotonic() - start,
                    total_bytes=meter.nbytes,
                    status=status,
                )

        # 记下这份列表的指纹与时间：达标后复核时拿来比「有没有推进」，
        # 省掉「再等一个分片时长」的成本（分片 10s 的源尤其重要）
        live_sig = playlist_signature(playlist)
        live_at = time.time()

        segments = self._segments(playlist, base)
        if not segments:
            return TestResult(
                url=url,
                reason="播放列表为空",
                elapsed=time.monotonic() - start,
                total_bytes=meter.nbytes,
                status=status,
            )

        # 播放列表层面的内容校验：加密方式、是不是伪直播短片
        if self.s.reject_drm:
            locked = playlist_drm(playlist)
            if locked:
                return TestResult(
                    url=url,
                    reason=locked,
                    reject_kind="drm",
                    elapsed=time.monotonic() - start,
                    total_bytes=meter.nbytes,
                    status=status,
                )
        if self.s.min_live_seconds > 0:
            short = short_vod_reason(playlist, self.s.min_live_seconds)
            if short:
                return TestResult(
                    url=url,
                    reason=short,
                    reject_kind="vod",
                    elapsed=time.monotonic() - start,
                    total_bytes=meter.nbytes,
                    status=status,
                )

        # 分片全是 .aac/.mp3 的 HLS，是电台不是电视台
        if self.s.reject_audio:
            radio = playlist_audio_only(playlist)
            if radio:
                return TestResult(
                    url=url,
                    reason=radio,
                    reject_kind="audio",
                    elapsed=time.monotonic() - start,
                    total_bytes=meter.nbytes,
                    status=status,
                )

        # AES-128 是标准 HLS 加密，播放器能正常解，只是我们解不了载荷，
        # 因此要跳过「载荷是否加密/是否静止画面」的判断，否则会误杀。
        aes128 = "METHOD=AES-128" in playlist.upper()
        if aes128 and self.s.reject_drm:
            key_bad = self._check_key(playlist, base, headers, verify)
            if key_bad:
                return TestResult(
                    url=url,
                    reason=key_bad,
                    reject_kind="drm",
                    elapsed=time.monotonic() - start,
                    total_bytes=meter.nbytes,
                    status=status,
                )

        # 测直播边缘，不是列表开头：滑动窗口直播里最前面那几片是最老的，
        # 编码器停了它们还躺在 CDN 缓存里，下得飞快却已经不能播。
        base_query = urlparse(base).query
        plan = self._edge_plan(segments, self.s.max_segments)
        got, probe, taps, bit_bytes, bit_seconds, status = self._grab_plan(
            plan, headers, verify, deadline, meter, base_query, status
        )
        if got <= 0 and len(segments) > len(plan):
            # 边缘整段取不到（有的源最新分片延迟发布），退回上一段窗口再试一次
            older = self._edge_plan(segments[: -self.s.max_segments], self.s.max_segments)
            got, probe, taps, bit_bytes, bit_seconds, status = self._grab_plan(
                older, headers, verify, deadline, meter, base_query, status
            )
        if got <= 0:
            reason = "分片下载失败" + (f"（HTTP {status}）" if status >= 400 else "")
            return TestResult(
                url=url,
                reason=reason,
                elapsed=time.monotonic() - start,
                total_bytes=meter.nbytes,
                status=status,
            )

        bitrate = 0.0
        if bit_seconds > 0 and bit_bytes > 0:
            bitrate = bit_bytes / 1024.0 / bit_seconds
        elif declared_bps > 0:
            bitrate = declared_bps / 8.0 / 1024.0
        loop = self.s.loop_detect and len(taps) >= 3 and len(set(taps)) == 1
        return self._measure(
            url,
            meter,
            start,
            resolution,
            status,
            probe,
            bitrate,
            encrypted=aes128,
            loop=loop,
            live_sig=live_sig,
            live_at=live_at,
        )

    @staticmethod
    def _edge_plan(
        segments: list[tuple[str, float]], count: int
    ) -> list[tuple[str, float]]:
        """挑要下载的分片：末尾（直播边缘）的 N 片，外加头部的 EXT-X-MAP 初始化段。

        EXT-X-MAP 里是 fMP4 的 moov——丢了就探不出分辨率，还会被误判成纯音频，
        所以初始化段永远跟着（时长记为 0，不参与码率计算）。
        """
        init = [item for item in segments if item[1] <= 0][:1]
        media = [item for item in segments if item[1] > 0]
        if not media:
            return init[:1]
        return init + media[-max(count, 1):]

    def _grab_plan(
        self,
        plan: list[tuple[str, float]],
        headers: dict,
        verify: bool,
        deadline: float,
        meter: _Meter,
        base_query: str,
        status: int,
    ) -> tuple[int, bytes, list[tuple[int, int]], int, float, int]:
        """按计划下载分片，返回 (字节数, 探测样本, 分片指纹, 码率字节, 码率时长, 状态码)。"""
        got = 0
        probe = b""
        taps: list[tuple[int, int]] = []   # (字节数, 内容指纹)，用于识别「伪直播」重复分片
        bit_bytes = 0                      # 只用「完整下载」的分片算码率
        bit_seconds = 0.0
        for seg, duration in plan:
            if meter.nbytes >= self.s.max_bytes or time.monotonic() >= deadline:
                break
            limit = self.s.max_bytes - meter.nbytes
            part = self._fetch_to_meter(seg, headers, verify, deadline, meter, limit)
            if part.n <= 0 and base_query and "?" not in seg:
                # 部分源要求分片继承播放列表的 token
                part = self._fetch_to_meter(
                    f"{seg}?{base_query}", headers, verify, deadline, meter, limit
                )
            if part.n > 0:
                got += part.n
                if not probe:
                    probe = part.tap
                if duration > 0:
                    taps.append((part.n, zlib.crc32(part.tap)))
                    # 算码率优先用 Content-Length——不必把整个分片下完，省时间也更准
                    if part.size > 0:
                        bit_bytes += part.size
                        bit_seconds += duration
                    elif part.complete:
                        bit_bytes += part.n
                        bit_seconds += duration
            else:
                status = part.status or status
                if got > 0:
                    break
        return got, probe, taps, bit_bytes, bit_seconds, status

    @staticmethod
    def _variants(playlist: str, base: str) -> list[tuple[int, str, str]]:
        """解析主播放列表：(带宽, 地址, 分辨率档位)。"""
        out: list[tuple[int, str, str]] = []
        bandwidth = 0
        bucket = ""
        for raw in playlist.splitlines():
            line = raw.strip()
            if not line:
                continue
            if line.startswith("#EXT-X-STREAM-INF"):
                m = re.search(r"BANDWIDTH=(\d+)", line)
                bandwidth = int(m.group(1)) if m else 0
                r = re.search(r"RESOLUTION=(\d+)\s*[xX]\s*(\d+)", line)
                bucket = bucket_from_size(int(r.group(1)), int(r.group(2))) if r else ""
                continue
            if line.startswith("#"):
                continue
            out.append((bandwidth, urljoin(base, line), bucket))
            bandwidth = 0
            bucket = ""
        out.sort(key=lambda item: item[0], reverse=True)
        return out

    @staticmethod
    def _segments(playlist: str, base: str) -> list[tuple[str, float]]:
        """解析媒体播放列表：(地址, 时长秒)。#EXT-X-MAP 的初始化段时长为 0。"""
        out: list[tuple[str, float]] = []
        duration = 0.0
        for raw in playlist.splitlines():
            line = raw.strip()
            if not line:
                continue
            if line.startswith("#EXTINF"):
                m = re.search(r"#EXTINF:\s*([\d.]+)", line)
                duration = float(m.group(1)) if m else 0.0
                continue
            if line.startswith("#EXT-X-MAP"):
                m = re.search(r'URI="([^"]+)"', line)
                if m:
                    out.append((urljoin(base, m.group(1)), 0.0))
                continue
            if line.startswith("#"):
                continue
            out.append((urljoin(base, line), duration))
            duration = 0.0
        return out

    def _check_key(
        self, playlist: str, base: str, headers: dict, verify: bool
    ) -> str:
        """AES-128 的密钥地址是否还能取到。只在明确返回错误状态码时判死。"""
        m = re.search(r'#EXT-X-(?:SESSION-)?KEY:[^\n]*URI="([^"]+)"', playlist)
        if not m:
            return ""
        uri = urljoin(base, m.group(1))
        try:
            with self._session().get(
                uri,
                headers=headers,
                stream=True,
                verify=verify,
                timeout=(3.0, 3.0),
                allow_redirects=True,
            ) as resp:
                if resp.status_code >= 400:
                    return f"加密密钥不可用（HTTP {resp.status_code}）"
                resp.raw.read(64)
        except Exception:  # noqa: BLE001 - 网络抖动不参与判定，避免误杀
            return ""
        return ""

    def _fetch_text(
        self, url: str, headers: dict, verify: bool, deadline: float, meter: _Meter
    ) -> tuple[str, int]:
        status = 0
        try:
            with self._session().get(
                url,
                headers=headers,
                stream=True,
                verify=verify,
                timeout=(self.s.connect_timeout, self.s.read_timeout),
                allow_redirects=True,
            ) as resp:
                status = resp.status_code
                if status >= 400:
                    return "", status
                pumped = self._pump(
                    resp, deadline, self.s.playlist_max_bytes, keep=self.s.playlist_max_bytes
                )
                meter.feed(pumped)
                return pumped.buf.decode("utf-8", "ignore").lstrip("\ufeff"), status
        except Exception:  # noqa: BLE001 - 单个变体失败不影响整体判定
            return "", status

    def _fetch_to_meter(
        self,
        url: str,
        headers: dict,
        verify: bool,
        deadline: float,
        meter: _Meter,
        limit: int,
    ) -> _Fetched:
        """抓一个分片。Content-Length 会被带回来——算码率时比下完整个分片省时间。"""
        if limit <= 0:
            return _Fetched()
        status = 0
        try:
            with self._session().get(
                url,
                headers=headers,
                stream=True,
                verify=verify,
                timeout=(self.s.connect_timeout, self.s.read_timeout),
                allow_redirects=True,
            ) as resp:
                status = resp.status_code
                if status >= 400:
                    return _Fetched(status=status)
                size = 0
                raw_len = resp.headers.get("Content-Length")
                if raw_len and raw_len.isdigit():
                    size = int(raw_len)
                pumped = self._pump(
                    resp,
                    deadline,
                    limit,
                    keep=256 * 1024,  # 分片一般从 IDR 开始，前 256KB 足够拿到 SPS
                    soft_bytes=self.s.soft_bytes,
                    soft_window=self.s.soft_window,
                )
                meter.feed(pumped)
                return _Fetched(
                    n=pumped.total,
                    status=status,
                    tap=pumped.buf,
                    complete=pumped.complete,
                    size=size,
                )
        except Exception:  # noqa: BLE001 - 单个分片失败按 0 处理
            return _Fetched(status=status)

    # ------------------------------------------------------------------ #
    # 工具
    # ------------------------------------------------------------------ #
    def _pump(
        self,
        resp: requests.Response,
        deadline: float,
        limit: int,
        keep: int = 0,
        soft_bytes: int = 0,
        soft_window: float = 0.0,
    ) -> _Pumped:
        """读数据直到 limit / deadline / 软阈值，并记录采样点。

        complete 只在流自然读完时为 True——被 limit 或软阈值截断都算不完整，
        这样算码率时只用真正下完的分片，避免把半截数据当成整段。
        """
        out = _Pumped()
        if limit <= 0:
            return out
        buf = bytearray()
        total = 0
        t_first = 0.0
        t_last = 0.0
        marks: list[tuple[float, int]] = []
        broken = False
        try:
            for chunk in resp.iter_content(chunk_size=65536):
                if not chunk:
                    continue
                now = time.monotonic()
                if t_first <= 0:
                    t_first = now
                t_last = now
                total += len(chunk)
                marks.append((now, total))
                if keep and len(buf) < keep:
                    buf.extend(chunk[: keep - len(buf)])
                if total >= limit or now >= deadline:
                    broken = True
                    break
                # 快源不必读满上限：攒够 soft_bytes 且窗口够长就收手
                if soft_bytes and total >= soft_bytes and (now - t_first) >= soft_window:
                    broken = True
                    break
        except (requests.exceptions.RequestException, OSError, ValueError):
            broken = True
        out.buf = bytes(buf)
        out.total = total
        out.t_first = t_first
        out.t_last = t_last
        out.complete = not broken
        out.marks = marks
        return out

    @staticmethod
    def _is_error_body(head: bytes) -> bool:
        sample = head.lstrip()[:64]
        if not sample:
            return True
        if sample[:1] in (b"<", b"{"):
            return True
        lowered = sample.lower()
        return (
            lowered.startswith(b"<!doctype")
            or lowered.startswith(b"<html")
            or lowered.startswith(b"http/")
        )

    def _measure(
        self,
        url: str,
        meter: _Meter,
        start: float,
        resolution: str,
        status: int,
        probe: bytes = b"",
        bitrate: float = 0.0,
        encrypted: bool = False,
        loop: bool = False,
        live_sig: tuple = (),
        live_at: float = 0.0,
    ) -> TestResult:
        """只负责给出客观测量值；是否达标交给 _finalize 判定。"""
        elapsed = time.monotonic() - start
        avg = meter.average_kbps(elapsed)
        steady = meter.steady_kbps(elapsed, self.s.warmup)
        window = max(meter.last - meter.first, 0.0)
        total = meter.nbytes
        if total < self.s.min_bytes:
            return TestResult(
                url=url,
                reason="数据量不足",
                elapsed=elapsed,
                total_bytes=total,
                status=status,
            )

        # 拿到字节 ≠ 能出画面。先过内容关，再看速度。
        if probe and not encrypted:
            if self.s.reject_drm:
                label = drm_label(probe)
                if label:
                    return TestResult(
                        url=url,
                        reason=f"DRM加密（{label}）",
                        reject_kind="drm",
                        elapsed=elapsed,
                        total_bytes=total,
                        status=status,
                    )
            stats = None
            if self.s.reject_audio or self.s.static_detect:
                stats = analyze_stream(probe)
            if self.s.reject_audio:
                # 没有视频轨的源（电台）测速正常，但打开只有声音、没有画面
                kind = payload_kind(probe)
                v_count, a_count = stream_kinds(probe)
                frames = stats.frames if stats else -1
                # 只在「看着像音频」时才去解 SPS：能解出 SPS 说明确实有视频，
                # 用来兜住 PMT 写错、或 HEVC 用了非标准 PID 的频道
                sps = (
                    probe_resolution(probe)
                    if kind == "ts" and frames == 0 and a_count > 0
                    else ""
                )
                radio = audio_reason(kind, v_count, a_count, probe, frames, bool(sps))
                if radio:
                    return TestResult(
                        url=url,
                        reason=radio,
                        reject_kind="audio",
                        elapsed=elapsed,
                        total_bytes=total,
                        status=status,
                    )
            if self.s.static_detect and stats is not None:
                bad = static_reason(stats, resolution or UNKNOWN)
                if bad:
                    return TestResult(
                        url=url,
                        reason=bad,
                        reject_kind="static",
                        elapsed=elapsed,
                        total_bytes=total,
                        status=status,
                    )
                if not resolution and stats.height:
                    resolution = bucket_from_size(stats.width, stats.height)

        if loop:
            # 相邻分片内容完全一样：不是直播，是把同一段视频反复切片
            return TestResult(
                url=url,
                reason="伪直播（相邻分片内容完全相同，只是循环播放）",
                reject_kind="loop",
                elapsed=elapsed,
                total_bytes=total,
                status=status,
            )

        if not resolution and probe:
            # 播放列表没写分辨率时，直接从码流 SPS 里读
            resolution = probe_resolution(probe)
        return TestResult(
            url=url,
            valid=True,
            speed_kbps=steady,
            speed_avg=avg,
            speed_peak=meter.peak_kbps(self.s.peak_window),
            speed_window=window,
            total_bytes=total,
            elapsed=elapsed,
            status=status,
            resolution=resolution,
            bitrate_kbps=bitrate,
            live_sig=live_sig,
            live_at=live_at,
        )
