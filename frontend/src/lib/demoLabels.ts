import type { DemoUsage } from "../types";

const reasons: Record<string, string> = {
  curated_demo_disabled: "本站暂未开启公开模型演示",
  public_demo_disabled: "公开演示已关闭",
  daily_limiter_unavailable: "访客调用限额暂时无法核验",
  billing_unavailable: "费用统计暂不可用",
  model_unavailable: "演示模型暂不可用",
  daily_budget_exhausted: "今日演示预算已用完",
  daily_ip_limit: "此 IP 过去 24 小时的模型演示次数已用完",
  budget_configuration_changed: "今日预算配置正在核对",
  unconfirmed_call: "上一次模型请求的费用尚待核对",
};

export function demoReason(code?: string | null) {
  return reasons[code ?? ""] ?? "真实模型演示暂不可用";
}

export function formatDemoCost(yuan: number) {
  return new Intl.NumberFormat("zh-CN", {
    style: "currency", currency: "CNY", minimumFractionDigits: 2, maximumFractionDigits: 6,
  }).format(yuan);
}

export function demoUsageStatus(usage: DemoUsage) {
  const parts = [];
  if (usage.pending_calls) parts.push(`${usage.pending_calls} 次处理中`);
  if (usage.unknown_calls) parts.push(`${usage.unknown_calls} 次用量待核对`);
  return parts.length ? " · " + parts.join(" · ") : "";
}
