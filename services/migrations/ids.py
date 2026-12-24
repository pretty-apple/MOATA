def text_id(prefix):  # mem_3f2a… 처럼 접두어로 종류를 알 수 있는 ID
    return f"text primary key default '{prefix}_' || replace(gen_random_uuid()::text, '-', '')"
