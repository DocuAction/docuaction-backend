"""TEMPORARY measurement on synthetic data. Removed before review."""
import asyncio, importlib.util, os, subprocess, sys, time, collections, pathlib
sys.path.insert(0, os.getcwd())
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from app.core.database import _normalize_url
import app.tefca_registry as pkg
from app.tefca_registry import supervisor_ops as new, priority_review as new_pr, models as reg

def load(name):
    src = subprocess.check_output(["git", "show", f"origin/main:app/tefca_registry/{name}.py"])
    p = pathlib.Path(f"/tmp/old_{name}.py"); p.write_bytes(src)
    spec = importlib.util.spec_from_file_location(f"old_{name}", p); m = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = m; spec.loader.exec_module(m); return m

SEED = [
 "CREATE TEMP TABLE e AS SELECT g, gen_random_uuid() id FROM generate_series(1,24563) g",
 "INSERT INTO tefca_reg_entities (id,name,entity_level,entity_type) SELECT id,'SYN '||g, CASE WHEN g<=11 THEN 'qhin' ELSE 'participant' END,'provider' FROM e",
 "INSERT INTO tefca_entity_relationships (id,parent_entity_id,child_entity_id,relationship_type,effective_date) SELECT gen_random_uuid(),p.id,c.id,'managed_by_qhin',current_date FROM e c JOIN e p ON p.g=1+(c.g%11) WHERE c.g>11",
 "INSERT INTO tefca_verifications (id,entity_id,source,verification_status) SELECT gen_random_uuid(),id,s, CASE WHEN s='sam' THEN 'unavailable' ELSE 'verified' END FROM e, unnest(array['nppes','pecos','leie','sam']) s",
 """INSERT INTO review_records (id,review_id,entity_id,source_record_id,created_at,verification_results)
    SELECT gen_random_uuid(),'REV-M-'||g, e.id, gen_random_uuid(), now(),
      jsonb_build_object('queue_source', CASE WHEN g%3=0 THEN 'RCE_DQ_HUMAN_REQUIRED' ELSE 'RCE_SAMPLE_REVIEW' END,
        'sample_id','s'||(g%11), 'dimensions',
        (SELECT jsonb_agg(jsonb_build_object('source','S'||i,'ref',md5(random()::text)||md5(random()::text),
            'detail',repeat('checked against the source record; ',18))) FROM generate_series(1,34) i WHERE g>0))
    FROM generate_series(1,35700) g JOIN e ON e.g=1+(g%24563)""",
 "UPDATE review_records SET verification_results = verification_results || jsonb_build_object('priority_case_id', gen_random_uuid()::text) WHERE review_id IN ('REV-M-1','REV-M-2','REV-M-3','REV-M-4','REV-M-5')",
 """INSERT INTO tefca_priority_cases (case_id,cor_reference,assigned_by,assigned_date,issue_description)
    SELECT (verification_results->>'priority_case_id')::uuid,'SYN','cor@synthetic.test',now(),'synthetic' FROM review_records WHERE verification_results ? 'priority_case_id'""",
 """INSERT INTO review_samples (id,sample_name,review_type,population_size,sample_size,confidence_level,margin_of_error,proportion)
    SELECT gen_random_uuid(),'SYN '||g,'weekly',2000,370,0.95,0.05,0.5 FROM generate_series(1,11) g""",
 """INSERT INTO sample_entities (id,sample_id,entity_id,review_id) SELECT gen_random_uuid(), s.id, e.id, 'REV-M-'||e.g
    FROM (SELECT id,row_number() over() n FROM review_samples) s JOIN e ON e.g%11=s.n-1 AND e.g<=4070""",
]

async def main():
    engine = create_async_engine(_normalize_url(os.environ["DATABASE_URL"]))
    async with engine.begin() as c:
        for s in SEED:
            t = time.perf_counter(); await c.execute(text(s)); print(f"seed {time.perf_counter()-t:5.1f}s {s[:50]}")
    async with engine.connect() as c:
        await c.execution_options(isolation_level="AUTOCOMMIT")
        await c.execute(text("VACUUM ANALYZE"))
        print((await c.execute(text("SELECT pg_size_pretty(pg_total_relation_size('review_records')), (SELECT avg(pg_column_size(verification_results))::int FROM review_records), (SELECT avg(length(verification_results::text))::int FROM review_records)"))).one())

    spent = collections.defaultdict(lambda: [0, 0.0])
    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def before(conn, cur, stmt, p, ctx, many): ctx._t = time.perf_counter()
    @event.listens_for(engine.sync_engine, "after_cursor_execute")
    def after(conn, cur, stmt, p, ctx, many):
        flat = " ".join(stmt.split())
        key = flat[:60] + " ... " + flat[flat.find(" FROM "):][:90]
        spent[key][0] += 1; spent[key][1] += time.perf_counter() - ctx._t

    old, old_pr = load("supervisor_ops"), load("priority_review")
    results = {}
    for label, mod, prm in (("OLD", old, old_pr), ("NEW", new, new_pr)):
        pkg.priority_review = prm; sys.modules["app.tefca_registry.priority_review"] = prm
        for view in ("dashboard", "qa_workload", "analyst_workload"):
            for attempt in (1, 2):
                spent.clear()
                async with AsyncSession(engine) as db:
                    t = time.perf_counter(); out = await getattr(mod, view)(db); total = time.perf_counter() - t
                print(f"\n== {label} {view} run {attempt}: {total:.2f}s, in statements {sum(v[1] for v in spent.values()):.2f}s")
            for k, (n, s) in sorted(spent.items(), key=lambda kv: -kv[1][1])[:9]:
                print(f"   {s:7.2f}s x{n:<4} {k}")
            out.pop("generated_at", None)
            if view == "dashboard":
                out["priority"].pop("generated_at", None)
            results[(label, view)] = out
    for view in ("dashboard", "qa_workload", "analyst_workload"):
        a, b = results[("OLD", view)], results[("NEW", view)]
        print("IDENTICAL" if repr(a) == repr(b) else "DIFFERENT " + str([k for k in a if a[k] != b[k]]), view)

    # plans for the slim read
    captured = []
    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def grab(conn, cur, stmt, p, ctx, many):
        if "jsonb_build_object" in stmt and not stmt.startswith("EXPLAIN"): captured.append((stmt, p))
    for label, mod in (("OLD", old), ("NEW", new)):
        async with AsyncSession(engine) as db:
            captured.clear(); await mod._slim_records(db, select(reg.ReviewRecord))
            stmt, p = captured[0]
            rows = (await (await db.connection()).exec_driver_sql("EXPLAIN (ANALYZE, BUFFERS) " + stmt, p)).all()
            print(f"\n== {label} slim read plan"); print("\n".join(r[0] for r in rows))
    await engine.dispose()

asyncio.run(main())
