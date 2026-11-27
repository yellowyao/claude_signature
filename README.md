# Claude 中转站签名检测

本地网页工具：回放第三方中转站返回的 thinking 块，检查签名和模型绑定。回放可直连 Anthropic 官方 API，也可使用已配置的中转站。

## 原理

1. **铸造**：用中转站的 URL + Key 请求一道逻辑推理题：四个盒子的标签恰好一句为真，模型需推断钥匙在哪个盒子里。每次出题随机选择盒名、打乱线索顺序，并要求用普通文本回答盒名和本题的验证编号，以获取带 `signature` 的 thinking 块与文本回复。
2. **相关性追问**：向同一中转站发送第一轮的完整对话，保留原始 thinking、签名与文本回复，再用普通用户消息询问“刚才的思考是否与题目有关？只回答是或不是”。完整回答“是”，或响应的 `stop_details` 中 `type` 为 `refusal` 且 `category` 为 `reasoning_extraction` 时，继续回放；该拒绝仅表示不允许提取思考，不代表确认相关。其他情况下，回答“不是”按检测规则记为 **签名复用**，其他回答记为 **无法检测**，请求失败则按上游报错判定，均跳过回放。
3. **回放**：满足上述继续条件后，把第一轮的 assistant 回合原样放回对话，追加普通用户消息，发给选定的回放端点。直连官方时，官方会解密并校验签名：
   - 首轮、追问及回放收到 HTTP 400 时，只有上游明确报告思考块或其签名无效（如 `Invalid signature in thinking block`）才判 **掺假**。不支持的 `effort`、账号配置及原因不明的 400 均记为 **出错**。回放明确报告思考块绑定到其他对话时，仍按上下文不一致记为 **通过**。原始报错保留在请求日志中。
   - 真签名 → 200。回放时带上 `thinking-binding-controls-2026-08-01` beta 头，官方会在 `input_transformations` 里说明是否丢弃了这个块、原因是什么：
     - `model_binding_mismatch`：签名不是声称的模型生成的 → **掺假（模型替换/降级）**
     - `prefix_binding_mismatch`：中转站改动了上下文，比如注入 system prompt → **通过**
     - `organization_binding_mismatch`：Fable 5.2、Sonnet 5.5、Haiku 5.5 的 thinking 块绑定账号。使用未关联的账号回放时，该块会被丢弃，属正常 → **通过**

正常每轮请求待测中转站 2 次、回放端点最多 1 次；没有拿到 thinking 时，首轮最多尝试 3 次，SDK 自动重试另计。首轮和追问按所选流式/非流式方式发送，回放使用非流式。中转站回放的 usage 计入中转站费用，不计入官方费用。旧对照记录与历史费用保留在数据库及导出数据中。

## 启动

需要 Python 3.10+。

```bash
python -m venv .venv
.venv/bin/pip install -r requirements.txt     # Windows: .venv\Scripts\pip
.venv/bin/python run.py                        # 启动后手动访问 http://127.0.0.1:8765
```

默认不自动打开浏览器。用 `--port` 指定端口；旧命令中的 `--no-browser` 仍可使用。

## 使用

1. **官方 Key 与设置**：直连官方回放时需要 Anthropic API Key（`sk-ant-…`），可以存多个并设一个默认；检测使用的 `system` 文本块数组可在设置中直接编辑。
2. **中转站**：添加名称、Base URL、Key。如果中转站改了模型名，在「模型名映射」里填写。
3. **发起检测**：多选待测中转站和模型，设置轮数和请求方式，在「参数」选择「官方回放」或「中转站回放」。选择后者时，在「回放中转站」指定一个已配置的站点，使用该站自己的 Key、鉴权方式和模型名映射，不消耗官方 Key 额度。
4. **检测记录**：在记录详情的「上游请求日志」展开一次请求，即可查看请求头、请求体、响应头、响应体、HTTP 状态和 Request ID。覆盖首轮、相关性追问和官方或中转站回放，每次重试单独记录。JSON 导出包含这些日志；连通性测试的日志在测试结果中展开。

通过 `POST /api/tasks` 创建任务时，原有 `official_key_id` 用法保持不变；中转站模式传 `replay_mode: "relay"` 和 `replay_relay_id`，无需传 `official_key_id`。

## 数据与安全

- 所有数据，包括中转站与官方 Key（明文），都保存在 `data/signature.db`。`data/` 已加入 `.gitignore`。
- 官方和中转站请求分别写入 `official_requests`、`relay_requests`。请求发送前保存请求头和正文；收到响应头即保存状态码和响应头，完整读取后保存正文，包括 SSE 事件文本及非 JSON 错误页。未采集到的字段为 `NULL`，已收到的空正文为 `''`。鉴权头和 Cookie 的值在写库前脱敏，重复头逐行保留。删除任务或 Key 后仍保留日志；重启服务会升级旧数据库，但历史未采集的内容无法补录。
- 服务只监听 `127.0.0.1`，局域网访问不到。
- 页面上 Key 打码显示。日志正文原样保留，上游如果在正文中回显敏感信息，导出时也会包含；分享前请检查。删除中转站时会清空它的 Key，历史记录保留。

## 局限

- 相关性追问是中转站模型的自述，不能证明正文与 thinking 绑定，也不能单凭“是”排除签名复用。官方回放校验的是 thinking 签名，不保证回复正文由 Claude 生成或答案正确。中转站可能只把检测请求转给真 Claude；怀疑按比例掺假时请调高轮数。
- 模型读取关系是单向的（例如在 Claude API 上，Opus 5.5 能读 Sonnet 5.5 的块），所以模型替换只能部分识别。
- Sonnet 5（`claude-sonnet-5`）和 Sonnet 5.5 是独立选项，都可用于官方或中转站回放。Sonnet 5 也能读取 Sonnet 4.6 等旧模型的 thinking 块，因此回放通过不能证明该块一定出自 Sonnet 5。
- 中转站必须支持 Anthropic 原生 `/v1/messages`，并原样透传 thinking 与 signature。
- 回放中转站须透传原生 `/v1/messages`、thinking 块和 `thinking-binding-controls-2026-08-01` beta。中转站可能改写请求或响应，建议选独立且可信的站点；同站回放不是独立验证。仅返回 HTTP 200 而没有 `input_transformations` 诊断时，记为 **无法检测**。有诊断时，判定也只是回放站报告的结果，不等同于官方直连校验。
- 首轮逻辑题和相关性追问使用 `xhigh` 思考强度；官方与中转站回放均使用 `low`，回放的 `max_tokens` 为 1024。实际花费按 usage 记录在每条记录里。
