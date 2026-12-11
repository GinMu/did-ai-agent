# GoPlus Python SDK 引入评估

结论:**可以引入**,固定 `goplus==0.2.6`,并继续通过 `GoPlusClient` 封装隔离 SDK。
风险主要是供应链与生成代码的工程约束,不是发现后门或恶意行为。

## 1. 包身份与来源

| 项 | 值 |
| --- | --- |
| PyPI | [`goplus`](https://pypi.org/project/goplus/) 0.2.6,2026-08-21 上传 |
| 作者 | GoPlus `service@gopluslabs.io` |
| 仓库 | [GoPlusSecurity/goplus-sdk-python](https://github.com/GoPlusSecurity/goplus-sdk-python) |
| 许可 | Apache-2.0 |
| Wheel | `goplus-0.2.6-py3-none-any.whl`,sha256 `4d19181de8…d9036a05` |
| 依赖 | `certifi>=14.05.14`、`six>=1.10`、`python_dateutil>=2.5.3`、`urllib3>=1.15.1` |

- 包名与官方文档 `pip install goplus` 一致,仓库在 GoPlusSecurity 组织下,不是同名仿冒包;
- 仓库 2023 年创建,最近提交 2026-08-21,Apache-2.0,未归档;
- 查询 OSV(PyPI / 0.2.6)未返回已知漏洞。

## 2. 代码审阅

对 wheel 解包后检查了入口与网络层:

- 没有 `eval` / `exec` / `subprocess` / `os.system` / 裸 socket;
- 只访问硬编码的 `https://api.gopluslabs.io/`,没有遥测、上报或第三方域名;
- `swagger_client/configuration.py` 的 `verify_ssl = True`,默认走 `certifi` 根证书;
- 没有安装脚本(wheel 安装不执行 `setup.py`),包内容只有 Python 代码与 LICENSE;
- 请求头由调用方传入,SDK 不会主动读取环境变量或本地凭证;
- `swagger_client/rest.py` 在 DEBUG 级别会打印响应体,但不打印请求头。

## 3. 风险与缓解

| 风险 | 说明 | 缓解 |
| --- | --- | --- |
| 生成代码的顶层包名 | 安装后会引入顶层 `swagger_client`,可能与其它 Swagger 生成包冲突 | 本项目没有同名依赖;升级时检查 `pip check`/导入冲突 |
| 默认无超时 | `rest.py` 不传 `_request_timeout` 时 `timeout=None` | 封装层每次调用都传 `_request_timeout=self._timeout` |
| Authorization 格式 | SDK 直接把传入字符串放进 `Authorization`,不会自动加 `Bearer ` | 封装层统一传 `Bearer <token>`;匿名模式传 `None` |
| 低社区关注度 | 仓库约 13 stars,审计者少 | 固定精确版本,`uv.lock` 记录 wheel/sdist 哈希;升级需 review |
| DEBUG 日志 | 响应体可能包含查询地址/代币数据 | 生产日志级别保持 INFO;不要把 SDK logger 开到 DEBUG |
| 匿名模式隐私 | 查询地址/URL 会发给 GoPlus | 与原先直接 HTTP 调用一致;敏感场景用自建代理或关闭 GoPlus |
| 包体较大 | 包含大量未使用的 API 模型与控制器 | 只在封装层导入 `auth/address/token/phishing_site` 四个模块 |

## 4. 接入方式

- 依赖:`goplus==0.2.6`(见 `pyproject.toml` / `uv.lock`);
- 封装:`src/did_ai_agent/intel/goplus.py` 的 `_SdkFacade`:
  - `Auth.get_access_token` 取 token;
  - `Address.address_security`、`Token.token_security`、`PushingSite.pushing_site_security`;
  - 统一 `.to_dict()` 转 dict,异常收口为 `GoPlusError`;
- 上层 `GoPlusIntel` 的缓存、落库、每笔调用上限逻辑不变;
- 测试用 `FakeSDK` 替换,不依赖网络与 `swagger_client` 模型。

## 5. 验证

- 匿名模式在临时虚拟环境里实测:地址、代币、钓鱼三个接口均返回 `code=1`;
- 项目测试 287 个全绿,GoPlus 相关用例覆盖字段映射、token 缓存/过期、业务错误、SDK 异常、
  限流上限、落库与降级;
- 容器内匿名模式实测仍能命中 GoPlus 风险。

## 6. 升级策略

1. 只允许精确版本,不接受 `>=`;
2. 升级前重复本评估:PyPI 元数据、wheel 哈希、OSV、diff 入口代码;
3. 升级后跑 `tests/test_goplus.py` 与容器内实测;
4. 如果后续需要更多 GoPlus 能力(交易模拟、dApp 安全),先单独评估再扩大导入面。
