"""매칭 작업을 만들 때의 회원과 하차 위치. 견적과 확보 전에 지금 값과 대조한다."""
from alembic import op

revision = "0014"
down_revision = "0013"


def upgrade():
    # 이미 등록된 작업은 근거를 알 수 없어 비워 둔다. 지금 값으로 채우지 않으며, 그 작업으로는 확보하지 않고 답 기한이 지나면 다시 찾는다
    op.execute("alter table dispatch_jobs add basis jsonb")


def downgrade():
    # 아직 확보하지 않은 작업은 이 열로만 바뀐 사람을 가려낸다. 확보한 뒤의 근거는 dispatch_context에 따로 있다
    op.execute("""
        do $$
        declare kept text;
        begin
          select string_agg(distinct job_id, ', ') into kept from dispatch_jobs join calls on dispatch_job_id = job_id
           where basis is not null and calls.status = 'REQUESTED';
          if kept is not null then
            raise exception '진행 중인 매칭 작업이 있어 되돌리지 않습니다: %', kept;
          end if;
        end $$""")
    op.execute("alter table dispatch_jobs drop basis")
