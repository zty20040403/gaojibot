"""Native status reads are fenced by the real command execution, not the model."""
from ...application.commands import CommandResult
from ...build_version import version_label
from ...model_billing_views import windows,status_lines
from ...budget_views import project,status_lines as budget_lines
from ...platform_delivery.conversation_control import state


def command(runtime,life,app):
    async def invoke(inbound,request):
        if request.argument:return CommandResult('syntax','用法：`/status`')
        version = version_label()
        if getattr(app,'model_billing',None) is None:
            return CommandResult('unavailable',f'## 版本\n\n`{version}`\n\n## 账单\n\n宿主逐请求账单尚未配置；本人回合用量请用 `/usage`，运行任务请用 `/task`。')
        def read():
            with life.effect_scope(inbound) as cursor:
                stopped = state(cursor,inbound.endpoint)['stopped']
                now = int(runtime.store.clock())
                totals = windows(cursor,inbound.endpoint,now=now)
                budget = project(cursor,(inbound.endpoint,),now=now)[0]
                return CommandResult('ok',f'## 会话状态\n\n- 版本：`{version}`\n- 本会话状态：'+('已停止' if stopped else '未停止')+
                    '\n\n## 本会话模型用量\n\n物理入口，不跟随历史别名。\n\n'+
                    '\n'.join('- '+line for line in status_lines(totals).splitlines())+
                    '\n\n仅统计已记录的模型请求；≥ 表示缺少用量。接线前旧用量不追算。\n\n## 今日预算\n\n'+
                    '\n'.join('- '+line for line in budget_lines(budget).splitlines()))
        return await runtime._calls(read)
    return invoke
