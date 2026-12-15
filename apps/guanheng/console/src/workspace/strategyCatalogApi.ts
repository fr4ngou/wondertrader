import { fetchReadJson } from '../api'

export type StrategyDefinition = {
  /** 部署登记、WT活动结果或已保存报告的策略身份。 */ strategy_id: string
  /** 同一来源实际发布的版本；null表示尚未发布。 */ strategy_version: string | null
  /** 稳定中文展示名称，不代表运行或执行资格。 */ display_name: string
  /** 稳定业务说明；历史报告可用其保存身份补充。 */ description: string
  /** 来源明确提供的历史版本；当前未提供时为空数组。 */ historical_versions: string[]
  /** 可带入此执行版本的原生回测报告身份。 */ archive_alias?: { id: string; version: string }
  /** 仅由独立登记提供时标识，运行状态单独读取。 */ catalog_status?: 'registered'
}
function text(value: unknown): value is string {
  return typeof value === 'string' && value.length > 0 && Array.from(value).length <= 256
    && !/[\u0000-\u001f\u007f]/.test(value)
    && !Array.from(value).some(point => point.length === 1 && /[\ud800-\udfff]/.test(point))
}

type RunningStrategy = StrategyDefinition & {
  /** 当前执行进程发布的策略业务阶段。 */ status_label: string
}

async function readStrategyCatalog(signal: AbortSignal) {
  const value = await fetchReadJson<unknown>('/v1/ui/strategy-catalog', '策略目录', signal)
  if (!value || typeof value !== 'object' || Array.isArray(value)) throw new Error('策略目录格式无效，请重新读取')
  const data = value as Record<string, unknown>
  if (data.schema !== 'guanheng.strategy-catalog.v1' || data.read_only !== true || data.scope !== 'registered-definitions'
    || !Array.isArray(data.strategies) || data.strategies.length > 65
    || data.strategies.some(item => !item || typeof item !== 'object'
      || ![item.strategy_id, item.display_name, item.description].every(text)
      || !(item.strategy_version === null || text(item.strategy_version))
      || (item.archive_alias !== undefined && (!text(item.archive_alias?.id) || !text(item.archive_alias?.version)))
      || !(item.catalog_status === undefined || item.catalog_status === 'registered')
      || !Array.isArray(item.historical_versions) || item.historical_versions.length > 32 || !item.historical_versions.every(text))
    || new Set(data.strategies.map(item => item.strategy_id + '@' + item.strategy_version)).size !== data.strategies.length) {
    throw new Error('策略目录格式无效，请重新读取')
  }
  return data
}

export async function fetchStrategyCatalog(signal: AbortSignal): Promise<StrategyDefinition[]> {
  return (await readStrategyCatalog(signal)).strategies as StrategyDefinition[]
}

export async function fetchRunningStrategies(signal: AbortSignal): Promise<RunningStrategy[] | null> {
  const data = await readStrategyCatalog(signal)
  const running = data.running
  if (running == null) return null
  const definitions = data.strategies as StrategyDefinition[]
  if (!Array.isArray(running) || running.length > 32 || running.some(row => !row || typeof row !== 'object'
    || !text(row.display_name) || !text(row.status_label)
    || !definitions.some(item => item.strategy_id === row.strategy_id && item.strategy_version === row.strategy_version))
    || new Set(running.map(row => row.strategy_id + '@' + row.strategy_version)).size !== running.length) {
    throw new Error('运行策略列表格式无效，请重新读取')
  }
  return running as RunningStrategy[]
}
