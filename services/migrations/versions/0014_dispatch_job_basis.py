"""매칭 작업을 만들 때의 회원과 하차 위치. 견적과 확보 전에 지금 값과 대조한다."""
from alembic import op

revision = "0014"
down_revision = "0013"


def lock(tables):
    """배차 쓰기를 멈추고 자료를 확인한다. 먼저 들어온 쓰기는 끝나기를 기다리고, 5초 안에 못 얻으면 아무것도 바꾸지 않고 실패한다."""
    op.execute("set local lock_timeout = '5s'")
    op.execute("select pg_advisory_xact_lock(2, 1)")  # dispatch.repository.lock과 같은 잠금
    op.execute(f"lock table {tables} in access exclusive mode")  # 이 잠금을 쓰지 않는 쓰기도 막는다. 순서는 배차 코드의 잠금 순서다


def upgrade():
    lock("dispatch_jobs, calls")
    # 이미 등록된 작업은 근거를 알 수 없어 비워 둔다. 지금 값으로 채우지 않으며, 그 작업으로는 확보하지 않고 답 기한이 지나면 다시 찾는다
    op.execute("alter table dispatch_jobs add basis jsonb")


def downgrade():
    lock("dispatch_jobs, calls")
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
