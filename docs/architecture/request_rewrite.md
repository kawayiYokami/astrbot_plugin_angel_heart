# 主脑请求重写

AngelHeart 在 `@filter.on_llm_request` 拦截已预填充的 `ProviderRequest`，用账本历史覆盖上游上下文。秘书决策不进主脑请求体。

开关：

- 群聊：`group_chat_enhancement`
- 私聊：`takeover_private_chat_context`
- 白名单开启时，非白名单会话不接管

入口是 `FrontDesk.rewrite_prompt_for_llm`。

## 历史从哪来

- **群聊**：必须用秘书判断点固化的切片，秘书看到的上下文和主脑看到的上下文同一边界。
- **私聊**：无秘书，从 `ConversationLedger` 读取；连续块过短时可冷启动补种。入场整理与补种互斥。
- 当前事件对应的消息从 `contexts` 中拆出，避免与 `req.prompt` 重复。

`MessageProcessor` 负责把账本内部消息转成上游 context：工具调用保持原结构，文本加结构化标签，图片按 Provider 能力决定是否保留。

## 临时注入

`req.contexts` 末尾只追加不保存的提醒：

1. 工作账本（第二人称，避免重复回答）
2. 群聊回复字数提醒（常规 / 焦点指令）

秘书决策、检索字段、`needs_search` 都不进主脑请求。

## 图片

按 Provider `modalities` 处理：

- 不支持 `image`：清空 `req.image_urls`，并过滤上下文中的图片块。主模型需要某张图细节时，再调用 `view_chat_image`。
- 支持 `image`，或未声明 / 空列表：
  - **当前消息自己的图**：走 AstrBot 原生 `req.image_urls`，由各 Provider 的 `assemble_context` 读成 base64。AngelHeart 会把附件路径换成账本缓存路径，避免引用已失效的临时文件。
  - **当前消息之前最近 7 条群友消息里的图**（`RECENT_IMAGE_MESSAGE_LIMIT`，助理和工具记录不占名额）：留在原消息里，由插件自己读成 data URI，格式收敛到 png / jpeg / webp / gif，其余重编码成 webp（`core/utils/image_inline.py`）。最长边超过 2000 的缩边重编码，按 base64 之后的长度判 5 MB；读不出、解不开、收敛不下来的直接拿掉，只留路径行。本轮防抖窗口里的消息和最近 7 条取并集。不交给上游解析本地路径：AstrBot 的 Anthropic 适配器转换历史时只认 data URI，其余直接丢弃；OpenAI 兼容接口收到本地路径会 400，坏块留在会话里每轮都失败（#104）。
  - **更早的图**：不带本体，只留 `[Image Ref n] 路径` 行，主模型需要时调用 `view_chat_image`。图片数量因此有上限（#51）。

防抖窗口本身只决定把哪些消息攒成一批交给秘书、哪一条作为当前消息放行；请求重建借用它的起止边界，窗口宽于 7 条时窗口里的图也保留本体。历史图片不再挂到当前这一轮的附件上（以前防抖窗口里的非当前图片会通过 `extra_user_content_parts` 再附一遍，和历史里的重复，而且位置会让模型以为是当前发言人发的）。

`image_caption_provider_id` 只供按需图片工具使用，不会自动为每张图生成描述。

## 仅 @ 无正文

秘书判定回复后放行主脑时，如果 `message_str` 为空且没有媒体 / 引用组件，AstrBot 核心会直接跳过 Agent。AngelHeart 已登记 `running` 工作，若不补正文，`assistant_busy` 会卡住同会话，直到 `running_timeout` 兜底。

放行前把 At 组件的显示名补回 `event.message_str`（无显示名时用 `@QQ号`），只改 `message_str`，原始组件链与账本内容不变。

## 模块关系

```text
main.delegate_prompt_rewriting
→ FrontDesk.rewrite_prompt_for_llm
   → 秘书判断点切片 / 私聊账本
   → MessageProcessor 转换
   → 工作账本 + 回复长度提醒
   → 按 Provider 能力过滤图片
   → 最近 7 条群友消息的图读成 data URI，其余只留路径
   → 覆盖 req.contexts / req.prompt / req.image_urls
```
