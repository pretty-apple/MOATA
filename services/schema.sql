-- 로컬은 postgres 컨테이너가 처음 만들어질 때, AWS는 api가 시작할 때 실행한다. 여러 번 실행해도 결과가 같아야 한다.
create extension if not exists postgis;

-- 확정된 조. 대기 풀·임시 확보는 Redis에 있고, 확정만 여기 남는다.
create table if not exists trips (
  group_id     text primary key,
  members      text[] not null,
  pickup       geography(point, 4326) not null,
  confirmed_at timestamptz not null default now()
);
