from __future__ import annotations

from abc import ABC, abstractmethod

from b2t.config import Settings
from b2t.models import DownloadResult, SourceRef
from b2t.progress import ProgressReporter


class Downloader(ABC):
    name = "downloader"

    @abstractmethod
    def download(
        self,
        source: SourceRef,
        settings: Settings,
        *,
        progress: ProgressReporter | None = None,
        cookie: str | None = None,
    ) -> DownloadResult:
        """下载来源。

        cookie：请求级 B 站登录 Cookie（"SESSDATA=...; bili_jct=..."），
        用于「充电专属 / 大会员」等需要登录的视频；不传则依次回落到
        环境变量 B2T_COOKIE / B2T_COOKIE_FILE / 本地 cookies.txt。
        """
        raise NotImplementedError
