"""GoPlus 恶意地址 API(官方标注为免费)。

鉴权两步:

1. `POST /api/v1/token`,body `{app_key, sign, time}`,
   `sign = sha1(app_key + time + app_secret)`;
2. `GET /api/v1/address_security/{address}?chain_id=N`,头 `Authorization: Bearer <token>`。

**免 key 也能查**:不配 app_key/app_secret 时走匿名模式(不带 Authorization),实测可用;
匿名模式限流更严、没有可用性承诺,只适合验证与小流量,生产建议申请 app_key。

响应里每个风险项都是字符串 `"1"`/`"0"`。我们只把 `"1"` 翻成中文原因,写进 facts 的
`address_flags`;查询结果按地址缓存(GoPlus 按次计费/限流,不能每笔交易都打)。

免费额度:官方文档只写"free",没有公开每日次数;免 key 匿名调用也没有公开配额。
查不到/超限时 `GoPlusError` 会被上层转成 `intel_missing=["goplus"]`,报告降级而不是判安全。
"""

from __future__ import annotations

import hashlib
import time
from typing import Any

import httpx

from ..risk.facts import TxFacts, counterparties, token_addresses
from .store import DomainFlag, Flag, IntelStore

SOURCE = "goplus"

# GoPlus 的风险字段 → 人话
RISK_FIELDS: dict[str, str] = {
    "phishing_activities": "钓鱼活动",
    "blacklist_doubt": "黑名单嫌疑",
    "stealing_attack": "盗币攻击",
    "sanctioned": "制裁名单",
    "mixer": "混币器",
    "money_laundering": "洗钱",
    "financial_crime": "金融犯罪",
    "cybercrime": "网络犯罪",
    "darkweb_transactions": "暗网交易",
    "blackmail_activities": "勒索",
    "fake_kyc": "虚假 KYC",
    "fake_token": "假代币",
    "fake_standard_interface": "伪造标准接口",
    "malicious_mining_activities": "恶意挖矿",
    "gas_abuse": "Gas 滥用",
    "honeypot_related_address": "蜜罐关联",
    "reinit": "重入风险",
}


# 代币安全字段 → 存进 facts 的 flag key;规则层再翻译成人话与等级
TOKEN_FLAGS: tuple[str, ...] = (
    "is_honeypot",
    "cannot_sell_all",
    "cannot_buy",
    "owner_change_balance",
    "hidden_owner",
    "selfdestruct",
    "is_airdrop_scam",
    "is_blacklisted",
    "mintable",
    "transfer_pausable",
    "trading_cooldown",
    "personal_slippage_modifiable",
    "slippage_modifiable",
    "external_call",
    "closed_source",
    "extreme_tax",
    "high_tax",
)


class GoPlusError(Exception):
    """查询失败(网络、配额、返回格式、业务错误码)。"""


def goplus_sign(app_key: str, timestamp: int, app_secret: str) -> str:
    """官方签名:sha1(app_key + time + app_secret),time 用十进制字符串拼接。"""
    raw = f"{app_key}{timestamp}{app_secret}"
    return hashlib.sha1(raw.encode()).hexdigest()


class GoPlusClient:
    """自动管理 access_token;`client` 可注入,测试不联网。"""

    def __init__(
        self,
        app_key: str,
        app_secret: str,
        base_url: str = "https://api.gopluslabs.io",
        timeout: float = 5.0,
        client: Any | None = None,
        clock: Any = time.time,
    ) -> None:
        self._app_key = app_key
        self._app_secret = app_secret
        self._base_url = base_url.rstrip("/")
        self._client = client or httpx.Client(timeout=timeout)
        self._clock = clock
        self._token: str | None = None
        self._expires_at = 0.0
        # 没配 key 就走匿名:不换 token、不带 Authorization
        self._anonymous = not (app_key and app_secret)

    @property
    def authenticated(self) -> bool:
        return not self._anonymous

    def check(self, address: str, chain_id: int) -> list[str]:
        """返回危险原因列表;空列表表示"这次查了,没命中"。失败抛 `GoPlusError`。"""
        token = self._access_token()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            response = self._client.get(
                f"{self._base_url}/api/v1/address_security/{address.lower()}",
                params={"chain_id": str(chain_id)},
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise GoPlusError(f"GoPlus 不可达:{exc}") from exc

        payload = self._json(response, "地址查询")
        if payload.get("code") != 1:
            raise GoPlusError(f"GoPlus 返回 {payload.get('code')}:{payload.get('message')}")
        result = payload.get("result") or {}
        return [label for field, label in RISK_FIELDS.items() if str(result.get(field)) == "1"]

    def token_security(self, address: str, chain_id: int) -> list[str]:
        """查代币安全,返回命中的 flag key 列表;不是代币时返回空。失败抛 GoPlusError。"""
        token = self._access_token()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            response = self._client.get(
                f"{self._base_url}/api/v1/token_security/{chain_id}",
                params={"contract_addresses": address.lower()},
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise GoPlusError(f"GoPlus 代币查询不可达:{exc}") from exc

        payload = self._json(response, "代币查询")
        if payload.get("code") != 1:
            raise GoPlusError(f"GoPlus 代币查询返回 {payload.get('code')}")
        result = payload.get("result") or {}
        item = result.get(address.lower())
        if not isinstance(item, dict):
            return []

        flags: list[str] = []
        for key in TOKEN_FLAGS:
            if key in {"extreme_tax", "high_tax", "closed_source"}:
                continue
            if str(item.get(key)) == "1":
                flags.append(key)
        for key in ("buy_tax", "sell_tax"):
            try:
                tax = float(item.get(key) or 0)
            except (TypeError, ValueError):
                continue
            if tax >= 0.5:
                flags.append("extreme_tax")
            elif tax >= 0.1:
                flags.append("high_tax")
        if str(item.get("is_open_source")) == "0":
            flags.append("closed_source")
        # 去重并保序
        return list(dict.fromkeys(flags))

    def phishing_site(self, url: str) -> bool:
        """GoPlus 钓鱼站点检测;失败抛 GoPlusError。"""
        token = self._access_token()
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        try:
            response = self._client.get(
                f"{self._base_url}/api/v1/phishing_site",
                params={"url": url},
                headers=headers,
            )
        except httpx.HTTPError as exc:
            raise GoPlusError(f"GoPlus 钓鱼查询不可达:{exc}") from exc
        payload = self._json(response, "钓鱼查询")
        if payload.get("code") != 1:
            raise GoPlusError(f"GoPlus 钓鱼查询返回 {payload.get('code')}")
        result = payload.get("result") or {}
        return str(result.get("phishing_site")) == "1"

    def _access_token(self) -> str | None:
        if self._anonymous:
            return None
        now = self._clock()
        if self._token and now < self._expires_at:
            return self._token
        timestamp = int(now)
        body = {
            "app_key": self._app_key,
            "sign": goplus_sign(self._app_key, timestamp, self._app_secret),
            "time": timestamp,
        }
        try:
            response = self._client.post(f"{self._base_url}/api/v1/token", json=body)
        except httpx.HTTPError as exc:
            raise GoPlusError(f"GoPlus token 请求失败:{exc}") from exc

        payload = self._json(response, "取 token")
        if payload.get("code") != 1:
            raise GoPlusError(f"GoPlus token 失败:{payload.get('message')}")
        token = (payload.get("result") or {}).get("access_token")
        if not token:
            raise GoPlusError("GoPlus 没有返回 access_token")
        expires_in = int((payload.get("result") or {}).get("expires_in") or 3600)
        self._token = token
        # 提前 60 秒过期,避免边界上拿着刚过期的 token
        self._expires_at = now + max(60, expires_in - 60)
        return token

    @staticmethod
    def _json(response: Any, what: str) -> dict[str, Any]:
        if response.status_code != 200:
            raise GoPlusError(f"GoPlus {what} 返回 HTTP {response.status_code}")
        try:
            payload = response.json()
        except ValueError as exc:
            raise GoPlusError(f"GoPlus {what} 返回非 JSON") from exc
        if not isinstance(payload, dict):
            raise GoPlusError(f"GoPlus {what} 返回格式异常")
        return payload


class GoPlusIntel:
    """把 GoPlus 查询结果合并进 facts;带本地缓存与每笔交易调用上限。"""

    @property
    def authenticated(self) -> bool:
        return self._client.authenticated

    def __init__(
        self,
        store: IntelStore,
        client: GoPlusClient,
        ttl_seconds: int = 86400,
        max_checks: int = 3,
        max_token_checks: int = 2,
        metrics: Any | None = None,
    ) -> None:
        self._store = store
        self._client = client
        self._ttl = ttl_seconds
        self._max_checks = max(0, max_checks)
        self._max_token_checks = max(0, max_token_checks)
        self._metrics = metrics

    def _count(self, kind: str, result: str) -> None:
        if self._metrics is not None:
            self._metrics.inc("goplus_checks_total", kind=kind, result=result)

    def enrich(self, facts: TxFacts) -> TxFacts:
        flags = dict(facts.address_flags)
        flag_sources = dict(facts.address_flag_sources)
        missing = list(facts.intel_missing)
        if not self._store.available:
            return facts

        checked = 0
        for address, _role in counterparties(facts):
            if address in flags:
                continue
            reasons, fresh = self._store.get_remote_check(address, facts.chain_id, SOURCE)
            if not fresh:
                if checked >= self._max_checks:
                    if SOURCE not in missing:
                        missing.append(SOURCE)
                    continue
                try:
                    reasons = self._client.check(address, facts.chain_id)
                except GoPlusError:
                    self._count("address", "error")
                    if SOURCE not in missing:
                        missing.append(SOURCE)
                    continue
                checked += 1
                self._store.put_remote_check(address, facts.chain_id, SOURCE, reasons, self._ttl)
                self._count("address", "hit" if reasons else "miss")
            elif reasons:
                self._count("address", "hit")
            else:
                self._count("address", "miss")
            if reasons:
                reason = "GoPlus 标记:" + "、".join(reasons)
                flags[address] = reason
                flag_sources[address] = SOURCE
                # 风险结果落库:TTL 过期或 GoPlus 关掉后仍然是本地情报
                self._store.remember_flags(
                    SOURCE,
                    [Flag(address=address, chain_id=facts.chain_id, reason=reason, source=SOURCE)],
                )

        token_flags = dict(facts.token_flags)
        token_missing = False
        for token in token_addresses(facts):
            if token in token_flags:
                continue
            if len(token_flags) >= self._max_token_checks:
                break
            local_flags = self._store.token_risk(token, facts.chain_id)
            if local_flags:
                token_flags[token] = local_flags
                continue
            cached, fresh = self._store.get_remote_check(token, facts.chain_id, "goplus-token")
            if fresh:
                if cached:
                    token_flags[token] = cached
                    self._store.remember_token_risk(token, facts.chain_id, cached, "goplus-token")
                continue
            contract = facts.contracts.get(token)
            if contract is not None and contract.is_contract is False:
                continue
            try:
                found = self._client.token_security(token, facts.chain_id)
            except GoPlusError:
                self._count("token", "error")
                token_missing = True
                continue
            self._store.put_remote_check(token, facts.chain_id, "goplus-token", found, self._ttl)
            self._count("token", "hit" if found else "miss")
            if found:
                token_flags[token] = found
                self._store.remember_token_risk(token, facts.chain_id, found, "goplus-token")

        origin_updates: dict[str, Any] = {}
        origin_missing = False
        origin_checked = False
        if facts.origin and not facts.origin_flagged:
            domain = facts.origin_domain or facts.origin
            cached, fresh = self._store.get_remote_check(domain, 0, "goplus-phishing")
            if fresh:
                origin_checked = True
                self._count("phishing", "hit" if cached else "miss")
                if cached:
                    origin_updates = {
                        "origin_flagged": True,
                        "origin_reason": "GoPlus 钓鱼站点",
                        "origin_source": "goplus-phishing",
                    }
                    self._store.remember_domains(
                        "goplus-phishing",
                        [
                            DomainFlag(
                                domain=domain,
                                reason="GoPlus 钓鱼站点",
                                source="goplus-phishing",
                            )
                        ],
                    )
            else:
                try:
                    hit = self._client.phishing_site(facts.origin)
                except GoPlusError:
                    self._count("phishing", "error")
                    origin_missing = True
                else:
                    origin_checked = True
                    self._count("phishing", "hit" if hit else "miss")
                    self._store.put_remote_check(
                        domain,
                        0,
                        "goplus-phishing",
                        ["phishing"] if hit else [],
                        self._ttl,
                    )
                    if hit:
                        origin_updates = {
                            "origin_flagged": True,
                            "origin_reason": "GoPlus 钓鱼站点",
                            "origin_source": "goplus-phishing",
                        }
                        self._store.remember_domains(
                            "goplus-phishing",
                            [
                                DomainFlag(
                                    domain=domain,
                                    reason="GoPlus 钓鱼站点",
                                    source="goplus-phishing",
                                )
                            ],
                        )

        if origin_checked:
            # 远端查成功(命中或排除)就算"这块查过了",不再因为本地库空而 missing
            origin_updates.setdefault("origin_intel_loaded", True)

        if token_missing:
            missing.append("token_security")
        if origin_missing:
            missing.append("goplus_phishing")

        return facts.model_copy(
            update={
                "address_flags": flags,
                "address_flag_sources": flag_sources,
                "token_flags": token_flags,
                "intel_missing": missing,
                **origin_updates,
            }
        )
