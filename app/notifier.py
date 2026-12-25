# -*- coding: utf-8 -*-
"""可选消息推送（PushPlus / Server酱 / 企业微信 / 飞书 / 钉钉 Webhook），永不抛出异常打断主循环。"""

from __future__ import annotations

from app.amap_collector import build_amap_session
from app.config import Settings

NOTIFY_TIMEOUT = 12


class Notifier:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings

    @property
    def enabled_channels(self) -> list[str]:
        channels: list[str] = []
        if self.settings.pushplus_token:
            channels.append("PushPlus")
        if self.settings.serverchan_key:
            channels.append("Server酱")
        if self.settings.webhook_url:
            channels.append("Webhook")
        return channels

    def send(self, title: str, content: str) -> list[str]:
        results: list[str] = []
        if not self.enabled_channels:
            return results

        with build_amap_session() as session:
            if self.settings.pushplus_token:
                try:
                    resp = session.post(
                        "https://www.pushplus.plus/send",
                        json={
                            "token": self.settings.pushplus_token,
                            "title": title,
                            "content": content,
                            "template": "txt",
                        },
                        timeout=NOTIFY_TIMEOUT,
                    )
                    data = resp.json() if resp.ok else {}
                    if resp.ok and int(data.get("code", -1)) == 200:
                        results.append("PushPlus:OK")
                    else:
                        results.append(f"PushPlus:FAIL({data.get('msg') or resp.status_code})")
                except Exception as exc:
                    results.append(f"PushPlus:ERR({exc.__class__.__name__})")

            if self.settings.serverchan_key:
                try:
                    resp = session.post(
                        f"https://sctapi.ftqq.com/{self.settings.serverchan_key}.send",
                        data={"title": title, "desp": content},
                        timeout=NOTIFY_TIMEOUT,
                    )
                    data = resp.json() if resp.ok else {}
                    if resp.ok and int(data.get("code", -1)) == 0:
                        results.append("Server酱:OK")
                    else:
                        results.append(f"Server酱:FAIL({data.get('message') or resp.status_code})")
                except Exception as exc:
                    results.append(f"Server酱:ERR({exc.__class__.__name__})")

            if self.settings.webhook_url:
                try:
                    text = f"{title}\n\n{content}"
                    url = self.settings.webhook_url
                    if "feishu.cn" in url or "larksuite.com" in url:
                        payload: dict[str, object] = {"msg_type": "text", "content": {"text": text}}
                    else:
                        payload = {"msgtype": "text", "text": {"content": text}}
                    resp = session.post(url, json=payload, timeout=NOTIFY_TIMEOUT)
                    if resp.ok:
                        results.append("Webhook:OK")
                    else:
                        results.append(f"Webhook:FAIL(HTTP {resp.status_code})")
                except Exception as exc:
                    results.append(f"Webhook:ERR({exc.__class__.__name__})")

        return results
