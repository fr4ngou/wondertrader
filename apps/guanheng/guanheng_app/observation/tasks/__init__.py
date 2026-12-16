"""注册使用公开来源的独立市场观察任务。"""

from ..contracts import SCHEMA_VERSION
from ..task_runner import TaskSpec
from .catalog import catalog_seed
from .ant_backup import index_backup_spec, macro_backup_spec, pb_backup_spec
from .ashare_daily import breadth_spec, breaknet_spec, structure_stock_spec, t2108_spec
from .derived_views import derived_spec
from .eastmoney_disclosures import annual_spec, executive_spec, gdp_spec, margin_spec, northbound_spec, shareholders_spec, shibor_spec
from .etf_and_cap import cap_spec, flow_spec
from .institutional import institutional_specs
from .market_and_macro import gov10y_spec
from .periodic_reports import fund_spec, legu_gdp_spec, legu_pb_spec, sgx_monthly_spec, wealth_index_spec
from .public_markets import exchange_specs, repo_spec, shenwan_spec, tencent_spec
from .structure_and_supply import broker_spec, index_spec, ipo_spec


def build_tasks(store, config) -> list[TaskSpec]:
    """使用空目录时登记展示契约，已有目录保留用户偏好和历史定义。"""
    store.write_catalog_meta(dict(schema_version=SCHEMA_VERSION, **catalog_seed()), initialize=True)
    specs = [factory(store, config) for factory in (
        flow_spec, cap_spec, broker_spec, index_spec, ipo_spec, executive_spec, gov10y_spec,
        breadth_spec, t2108_spec, structure_stock_spec, breaknet_spec, gdp_spec, margin_spec,
        northbound_spec, shibor_spec, annual_spec, shareholders_spec, tencent_spec, shenwan_spec, repo_spec, derived_spec,
        fund_spec, sgx_monthly_spec, wealth_index_spec, legu_gdp_spec, legu_pb_spec,
        pb_backup_spec, index_backup_spec, macro_backup_spec)]
    return specs + exchange_specs(store, config) + institutional_specs(store, config)

