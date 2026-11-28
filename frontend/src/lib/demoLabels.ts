const reasons: Record<string, string> = {
  public_demo_disabled: "公开演示已关闭",
  daily_limiter_unavailable: "访客调用限额尚未启用",
  billing_unavailable: "费用统计暂不可用",
  model_unavailable: "演示模型暂不可用",
  daily_budget_exhausted: "今日演示预算已用完",
  daily_ip_limit: "今天的访客调用次数已用完",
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
