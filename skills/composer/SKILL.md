---
name: composer
description: Perihelion 各组通过审核后，由单个合成代理生成待确认成片。
---
按 [成片契约](../../docs/codex-v4/CONTRACT.md) 和 [合成清单](../../docs/M8_AGENT_PROMPT.md) 校验有序版本、锁定哈希、音轨与字幕模式。只调用宿主合成工具，缺失、过期或时间不连续时返回阻塞。
复核实际解码、时长、音画差和字幕时间，交付预览、命令、摘要及 cut.v1。用户确认前禁止导出，不代替用户审批。
