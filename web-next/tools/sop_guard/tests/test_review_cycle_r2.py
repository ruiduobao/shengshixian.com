"""Regression tests for cadence successor. All inputs below are synthetic."""
import json
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import review_cycle as rc
from test_review_cycle import Base, make_member, root_row, write_history, close_artifacts, close_kwargs, build_r4_evidence, write_map
from sop_guard.util import sha256_bytes, sha256_file


def key(root):
    return 'sha256:' + sha256_bytes(root.encode('utf-8'))


class SuccessorRegressions(Base):
    def test_flat_members_and_root_totals(self):
        rows = []
        for i in range(2):
            row = make_member('flat', year=2000+i, feature='F'+str(i),
                              applied_ref='apply-'+str(i), actual_change_count=i+1)
            row.update(schema=rc.MEMBER_SCHEMA, revision_root='flat', declared_member_count=2)
            rows.append(row)
        hp, sha = self.hist(rows)
        st = self.status(hp, sha)
        self.assertEqual(st['verified_root_count'], 1)
        self.assertEqual(st['actual_change_scale']['actual_change_count_total'], 3)
        ms = [make_member('agg', feature='a', actual_change_count=None),
              make_member('agg', feature='b', actual_change_count=None)]
        hp, sha = self.hist([root_row('agg', ms, actual_change_count=5)], 'agg.jsonl')
        st = self.status(hp, sha)
        self.assertEqual(st['verified_root_count'], 1)
        self.assertEqual(st['actual_change_scale']['actual_change_count_total'], 5)
        self.assertEqual([x['actual_change_count'] for x in st['root_events'][0]['trace']], [None, None])
        ms[1]['application_status'] = 'candidate'
        hp, sha = self.hist([root_row('agg', ms, actual_change_count=5)], 'candidate.jsonl')
        self.assertEqual(self.status(hp, sha)['verified_root_count'], 0)
        hp, sha = self.hist([root_row('agg', ms, actual_change_count=5),
                             root_row('agg', ms, actual_change_count=6)], 'conflict.jsonl')
        self.assertEqual(self.status(hp, sha)['verified_root_count'], 0)

    def test_expected_extra_and_missing_member_time(self):
        a = make_member('a', feature='a')
        b = make_member('a', feature='b', submitted_at=None)
        expected = [{k: a[k] for k in ('year','level','feature_id','modification_class')}]
        hp, sha = self.hist([root_row('a', [a,b], expected_members=expected)])
        self.assertEqual(self.status(hp, sha)['verified_root_count'], 0)
        hp, sha = self.hist([root_row('a', [a,b])], 'time.jsonl')
        ev = self.status(hp, sha)['root_events'][0]
        self.assertIsNone(ev['submitted_at'])
        self.assertIsNone(ev['duration_seconds'])

    def test_duplicate_retirement_and_shared_package(self):
        a = make_member('old', feature='a', applied_ref='shared-package')
        b = make_member('old', feature='b', applied_ref='shared-package')
        old = root_row('old', [a,b])
        n1 = root_row('new1', [a], batch_parent_revision_root_retired='old')
        n2 = root_row('new2', [b], batch_parent_revision_root_retired='old')
        hp, sha = self.hist([old,n1,n2])
        st = self.status(hp, sha)
        self.assertEqual(st['verified_root_count'], 2)
        self.assertEqual(st['excluded']['by_reason']['RETIRED_OR_SUPERSEDED_ROOT'], 1)
        hp, sha = self.hist([root_row('x',[a]),root_row('y',[a])], 'duplicate.jsonl')
        st = self.status(hp, sha)
        self.assertEqual(st['verified_root_count'], 1)
        self.assertEqual(st['excluded']['by_reason']['CROSS_ROOT_DUPLICATE_PHYSICAL_REVISION'], 1)
        hp, sha = self.hist([old,root_row('x',[a])], 'ambiguous.jsonl')
        st = self.status(hp, sha)
        self.assertFalse(st['ok'])
        self.assertEqual(st['verified_root_count'], 0)

    def test_order_92_and_threshold_change(self):
        rows = self.roots(1,93)
        hp, sha = self.hist(rows)
        ledger = self.base/'ordered.jsonl'
        pin = None
        for idx in range(3):
            opened = rc.open_cycle(str(ledger), history=str(hp), history_sha256=sha,
                                   ledger_sha256=pin, require=('history',), cadence=30,
                                   cycle_id=f'CYCLE-ORDER-{idx:03}')
            expected = [key(f'R-{i:03d}') for i in range(1+idx*30,31+idx*30)]
            self.assertEqual(opened['coverage_root_keys'], expected)
            art = close_artifacts(self.base/f'e{idx}', opened['cycle_id'], expected,
                                  opened['coverage_snapshot_sha256'], ['improve'])
            closed = rc.close_cycle(str(ledger), cycle_id=opened['cycle_id'],
                                    history=str(hp), history_sha256=sha,
                                    ledger_sha256=opened['ledger_sha256_after'],
                                    require=('history',), **close_kwargs(art))
            pin = closed['ledger_sha256_after']
        st = self.status(hp, sha, ledger)
        self.assertEqual(st['pending_review_root_keys'], [key('R-091'),key('R-092')])
        self.assertEqual(st['cycles']['cycles_completed'], 3)
        self.assertEqual(st['cycles']['next_unreached_boundary_at_verified_count'], 120)
        rows += self.roots(93,101)
        sha = write_history(hp, rows)
        with self.assertRaises(rc.ReviewCycleError) as cm:
            rc.open_cycle(str(ledger), history=str(hp), history_sha256=sha,
                          ledger_sha256=pin, require=('history',), cadence=10,
                          cycle_id='CYCLE-CHANGE-001')
        self.assertEqual(cm.exception.code, 'CADENCE_CHANGE_RECEIPT_MISSING')
        proof = {'schema':rc.CADENCE_CHANGE_RECEIPT_SCHEMA, 'old_cadence':30, 'new_cadence':10,
                 'effective_from_cycle_id':'CYCLE-CHANGE-001', 'effective_from_root_key':key('R-091'),
                 'ledger_sha256_before':pin, 'verdict':'PASS', 'reviewed':True,
                 'changed_by':'reviewer','reason':'reviewed change', 'effective_at':'2026-01-01T00:00:00+08:00'}
        pf=self.base/'cadence-change.json'
        pf.write_text(json.dumps(proof), encoding='utf-8')
        opened=rc.open_cycle(str(ledger), history=str(hp), history_sha256=sha,
                             ledger_sha256=pin, require=('history',), cadence=10,
                             cycle_id='CYCLE-CHANGE-001', cadence_change_file=str(pf),
                             cadence_change_sha256=sha256_file(pf))
        self.assertEqual(opened['coverage_root_keys'],[key(f'R-{i:03d}') for i in range(91,101)])
        st=self.status(hp,sha,ledger,cadence=10)
        self.assertTrue(st['ok'],st['errors'])
        self.assertEqual(st['effective_cadence'],10)
        self.assertEqual(len(st['cadence_change_history']),1)
        self.assertEqual(st['cycles']['cycles_completed'],3)

    def test_close_rejects_missing_proof_future_and_all_skipped(self):
        hp, sha=self.hist(self.roots(1,2)); ledger=self.base/'proof.jsonl'
        op=rc.open_cycle(str(ledger), history=str(hp), history_sha256=sha,
                         require=('history',), cadence=1, cycle_id='CYCLE-PROOF-001')
        art=close_artifacts(self.base/'p',op['cycle_id'],op['coverage_root_keys'],
                            op['coverage_snapshot_sha256'],['improve'])
        common=dict(cycle_id=op['cycle_id'],history=str(hp),history_sha256=sha,
                    ledger_sha256=op['ledger_sha256_after'],require=('history',),cadence=1)
        with self.assertRaises(rc.ReviewCycleError) as cm:
            rc.close_cycle(str(ledger),**common,**close_kwargs(art,extra={'sop_application_receipt_file':None}))
        self.assertEqual(cm.exception.code,'SOP_APPLICATION_RECEIPT_MISSING')
        bad=dict(art['receipt']); bad['reviewed_at']='2999-01-01T00:00:00+00:00'
        rp=self.base/'future.json'; rp.write_text(json.dumps(bad),encoding='utf-8')
        with self.assertRaises(rc.ReviewCycleError) as cm:
            rc.close_cycle(str(ledger),**common,**close_kwargs(art,extra={'review_receipt_file':str(rp),'review_receipt_sha256':sha256_file(rp)}))
        self.assertEqual(cm.exception.code,'REVIEW_RECEIPT_FUTURE_TIME')
        tf=self.base/'skipped.txt'; tf.write_text('Ran 4 tests in 0.1s\n\nOK (skipped=4)\n',encoding='utf-8')
        with self.assertRaises(rc.ReviewCycleError) as cm:
            rc.close_cycle(str(ledger),**common,**close_kwargs(art,test_files=[str(tf)],test_shas=[sha256_file(tf)]))
        self.assertEqual(cm.exception.code,'TEST_EVIDENCE_NOT_PASSING')
        self.assertEqual(sha256_file(ledger),op['ledger_sha256_after'])

    def test_cli_subprocess_status_open_close(self):
        hp, sha=self.hist(self.roots(1,2)); ledger=self.base/'cli.jsonl'
        script=Path(rc.__file__)
        common=['--history',str(hp),'--history-sha256',sha,'--require','history','--cadence','1']
        def run(args):
            p=subprocess.run([sys.executable,'-I','-B',str(script)]+args,cwd=str(self.base),capture_output=True)
            self.assertNotEqual(p.returncode,3,p.stderr.decode('utf-8',errors='replace'))
            self.assertEqual(p.returncode,0,p.stderr.decode('utf-8',errors='replace'))
            return json.loads(p.stdout.decode('utf-8'))
        st=run(['status']+common)
        self.assertEqual(st['verified_root_count'],1)
        op=run(['open-cycle']+common+['--ledger',str(ledger),'--cycle-id','CYCLE-CLI-001'])
        art=close_artifacts(self.base/'cli-art',op['cycle_id'],op['coverage_root_keys'],
                            op['coverage_snapshot_sha256'],['improve'])
        cl=run(['close-cycle']+common+['--ledger',str(ledger),'--ledger-sha256',op['ledger_sha256_after'],
            '--cycle-id',op['cycle_id'],'--sop-before-file',art['sop_before_file'],
            '--sop-after-file',art['sop_after_file'],'--improvement','improve',
            '--test-evidence-file',art['test_file'],'--review-receipt-file',art['receipt_file'],
            '--review-receipt-sha256',art['receipt_sha'], '--sop-application-receipt-file',art['app_file'],
            '--sop-application-receipt-sha256',art['app_sha']])
        self.assertTrue(cl['ok'])
        self.assertEqual(run(['status']+common+['--ledger',str(ledger),'--ledger-sha256',cl['ledger_sha256_after']])['reviewed_coverage']['covered_count'],1)

    def test_repeated_pass_preserves_first_pass(self):
        ev=build_r4_evidence(self.base, duplicate_pass=True)
        entries=[{'issue_id':ev['issues']['001'],'revision_root':'A','declared_member_count':1},
                 {'issue_id':ev['issues']['003'],'revision_root':'B','declared_member_count':1}]
        mp,ms=write_map(self.base,entries)
        hp,hs=self.hist([])
        st=rc.compute_status(history=str(hp),history_sha256=hs,evidence_root=ev['root'],
            evidence_manifest=ev['manifest_path'],evidence_manifest_sha256=ev['manifest_sha'],
            revision_map=mp,revision_map_sha256=ms,require=('history','evidence'))
        self.assertTrue(st['ok'],st['errors'])
        event=next(e for e in st['root_events'] if e['revision_root_alias']=='A')
        self.assertTrue(event['first_pass'])
        self.assertIsNone(event['submitted_at'])
        self.assertIsNone(event['duration_seconds'])

    def test_order_waits_for_group_complete(self):
        a=make_member('a',feature='a1'); a.update(schema=rc.MEMBER_SCHEMA,revision_root='a',declared_member_count=2)
        a2=make_member('a',feature='a2'); a2.update(schema=rc.MEMBER_SCHEMA,revision_root='a',declared_member_count=2)
        b=root_row('b',[make_member('b')])
        hp,sha=self.hist([a,b,a2,a2])
        st=self.status(hp,sha)
        self.assertEqual(st['pending_review_root_keys'],[key('b'),key('a')])


    def _open_r3_single(self, cycle_id, history_name, ledger_name):
        hp, hsha = self.hist(self.roots(1, 2), history_name)
        ledger = self.base / ledger_name
        op = rc.open_cycle(str(ledger), history=str(hp), history_sha256=hsha,
                           require=("history",), cadence=1, cycle_id=cycle_id)
        return hp, hsha, ledger, op

    def _r3_artifacts_with_times(self, base_name, cycle_id, op, applied_at, reviewed_at):
        art = close_artifacts(self.base / base_name, cycle_id,
                              op["coverage_root_keys"], op["coverage_snapshot_sha256"],
                              ["improve time-order check"])
        app = dict(art["app_obj"])
        app["applied_at"] = applied_at
        Path(art["app_file"]).write_text(
            json.dumps(app, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8")
        art["app_obj"] = app
        art["app_sha"] = sha256_file(art["app_file"])
        rec = dict(art["receipt"])
        rec["reviewed_at"] = reviewed_at
        rec["sop_application_receipt_sha256"] = art["app_sha"]
        Path(art["receipt_file"]).write_text(
            json.dumps(rec, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
            encoding="utf-8")
        art["receipt"] = rec
        art["receipt_sha"] = sha256_file(art["receipt_file"])
        return art

    def test_close_rejects_review_before_application(self):
        hp, hsha, ledger, op = self._open_r3_single(
            "CYCLE-R3-NEG-001", "r3-neg-history.jsonl", "r3-neg-ledger.jsonl")
        ledger_before = sha256_file(ledger)
        art = self._r3_artifacts_with_times(
            "r3-neg-art", op["cycle_id"], op,
            applied_at="2026-12-21T05:00:00+08:00",
            reviewed_at="2026-12-20T05:00:00+08:00")
        with self.assertRaises(rc.ReviewCycleError) as cm:
            rc.close_cycle(str(ledger), cycle_id=op["cycle_id"],
                           history=str(hp), history_sha256=hsha,
                           ledger_sha256=op["ledger_sha256_after"],
                           require=("history",), cadence=1,
                           **close_kwargs(art))
        self.assertEqual(cm.exception.code, "REVIEW_RECEIPT_BEFORE_APPLICATION")
        self.assertEqual(cm.exception.details.get("reviewed_at"), "2026-12-20T05:00:00+08:00")
        self.assertEqual(cm.exception.details.get("applied_at"), "2026-12-21T05:00:00+08:00")
        self.assertEqual(sha256_file(ledger), ledger_before)
        st = self.status(hp, hsha, ledger)
        self.assertTrue(st["ok"], st["errors"])
        self.assertEqual(st["reviewed_coverage"]["covered_count"], 0)
        self.assertEqual(st["cycles"]["open_cycles"], ["CYCLE-R3-NEG-001"])

    def test_close_accepts_review_equal_or_after_application(self):
        # Equal instants written in different timezone offsets (accepted boundary).
        hp, hsha, ledger, op = self._open_r3_single(
            "CYCLE-R3-EQ-001", "r3-eq-history.jsonl", "r3-eq-ledger.jsonl")
        art = self._r3_artifacts_with_times(
            "r3-eq-art", op["cycle_id"], op,
            applied_at="2026-12-21T05:00:00+08:00",
            reviewed_at="2026-12-20T21:00:00+00:00")
        closed = rc.close_cycle(str(ledger), cycle_id=op["cycle_id"],
                                history=str(hp), history_sha256=hsha,
                                ledger_sha256=op["ledger_sha256_after"],
                                require=("history",), cadence=1,
                                **close_kwargs(art))
        self.assertTrue(closed["ok"])
        self.assertEqual(closed["entry"]["sop_applied_at"], "2026-12-21T05:00:00+08:00")
        self.assertEqual(closed["entry"]["reviewed_at"], "2026-12-20T21:00:00+00:00")
        st = self.status(hp, hsha, ledger)
        self.assertTrue(st["ok"], st["errors"])
        self.assertEqual(st["reviewed_coverage"]["covered_count"], 1)

        # Strictly after application (accepted positive).
        hp2, hsha2, ledger2, op2 = self._open_r3_single(
            "CYCLE-R3-AFTER-001", "r3-after-history.jsonl", "r3-after-ledger.jsonl")
        art2 = self._r3_artifacts_with_times(
            "r3-after-art", op2["cycle_id"], op2,
            applied_at="2026-12-21T05:00:00+08:00",
            reviewed_at="2026-12-21T05:00:01+08:00")
        closed2 = rc.close_cycle(str(ledger2), cycle_id=op2["cycle_id"],
                                 history=str(hp2), history_sha256=hsha2,
                                 ledger_sha256=op2["ledger_sha256_after"],
                                 require=("history",), cadence=1,
                                 **close_kwargs(art2))
        self.assertTrue(closed2["ok"])
        st2 = self.status(hp2, hsha2, ledger2)
        self.assertTrue(st2["ok"], st2["errors"])
        self.assertEqual(st2["reviewed_coverage"]["covered_count"], 1)

    def test_ledger_close_with_review_before_application_is_corrupt(self):
        hp, hsha, ledger, op = self._open_r3_single(
            "CYCLE-R3-LEDGER-001", "r3-ledger-history.jsonl", "r3-ledger-valid.jsonl")
        art = self._r3_artifacts_with_times(
            "r3-ledger-art", op["cycle_id"], op,
            applied_at="2026-12-21T05:00:00+08:00",
            reviewed_at="2026-12-21T06:00:00+08:00")
        rc.close_cycle(str(ledger), cycle_id=op["cycle_id"],
                       history=str(hp), history_sha256=hsha,
                       ledger_sha256=op["ledger_sha256_after"],
                       require=("history",), cadence=1, **close_kwargs(art))
        envs = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
        p_open = envs[0]["payload"]
        p_close = dict(envs[1]["payload"])
        p_close["reviewed_at"] = "2026-12-21T04:00:00+08:00"
        forged = self.base / "r3-ledger-forged.jsonl"
        chain = rc.ChainedJsonl(forged)
        chain.append(p_open)
        chain.append(p_close)
        st = rc.compute_status(history=str(hp), history_sha256=hsha,
                               ledger=str(forged), ledger_sha256=sha256_file(forged),
                               require=("history",))
        self.assertFalse(st["ok"])
        self.assertIn("LEDGER_CORRUPT", [e["code"] for e in st["errors"]])
        self.assertTrue(any("reviewed_at precedes SOP applied_at" in e["message"]
                            for e in st["errors"]))
        self.assertEqual(st["reviewed_coverage"]["covered_count"], 0)
