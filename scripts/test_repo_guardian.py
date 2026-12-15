import importlib.util
import json
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch
from datetime import datetime, timezone, timedelta


def module(name):
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(name + '.py'))
    result = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(result)
    return result


guardian = module('repo_guardian')
probe = module('resource_probe')


class GuardianTests(unittest.TestCase):
    def test_deadline_pressure_moves_preservation_earlier(self):
        now = datetime(2026, 12, 10, tzinfo=timezone.utc)
        rows = [{'id': i, 'expired': False, 'expires_at': (now + timedelta(days=10)).isoformat()}
                for i in range(200)]
        selected, plan = guardian.predictive_archive_plan(rows, set(), None, now)
        self.assertEqual(len(selected), 200)
        self.assertEqual(plan['baseline_count'], 0)
        self.assertEqual(plan['early_selected'], 200)
        self.assertEqual(plan['required_today'], 40)
        self.assertEqual(plan['projected_shortfall_before_action'], 20)
        self.assertEqual(plan['service_basis'], 'BASELINE_ASSUMPTION')

    def test_no_pressure_no_early_archiving_and_no_duplicates(self):
        now = datetime(2026, 12, 10, tzinfo=timezone.utc)
        rows = [{'id': i, 'expired': i == 1, 'expires_at': (now + timedelta(days=d)).isoformat()}
                for i, d in enumerate([3, 3, 3, 10, 15])]
        selected, plan = guardian.predictive_archive_plan(rows, {0}, None, now)
        self.assertEqual([a['id'] for a in selected], [2])
        self.assertEqual(plan['early_selected'], 0)

    def test_slow_actual_service_and_missed_guardian_runs(self):
        now = datetime(2026, 12, 10, tzinfo=timezone.utc)
        rows = [{'id': i, 'expires_at': (now + timedelta(days=12)).isoformat()} for i in range(12)]
        previous = {'observed_at': (now - timedelta(days=3)).isoformat(),
                    'archive_plan': {'applied': True, 'completed': 2, 'pending_selected': 10}}
        selected, plan = guardian.predictive_archive_plan(rows, set(), previous, now)
        self.assertEqual(len(selected), 12)
        self.assertEqual(plan['assumed_service_per_run'], 2)
        self.assertEqual(plan['observed_cadence_days'], 3)
        self.assertEqual(plan['required_today'], 6)
        self.assertEqual(plan['service_basis'], 'OBSERVED_BACKLOG_SERVICE')
        previous['archive_plan']['applied'] = False
        self.assertEqual(guardian.predictive_archive_plan(rows, set(), previous, now)[1]['early_selected'], 0)

    def test_source_blob_checks_git_identity_and_size(self):
        import hashlib
        with tempfile.TemporaryDirectory() as temp:
            p=Path(temp)/'blob'; p.write_bytes(b'abc')
            sha=hashlib.sha1(b'blob 3\0abc').hexdigest()
            guardian.verify_git_blob(p,sha,3)
            with self.assertRaises(ValueError):guardian.verify_git_blob(p,sha,4)
            p.write_bytes(b'bad')
            with self.assertRaises(ValueError):guardian.verify_git_blob(p,sha,3)

    def test_source_backup_does_not_hide_growth_or_size_warning(self):
        now=datetime.now(timezone.utc)
        item={'branch':'data','path':'prices','bytes':30*guardian.MIB,'backup_verified':True}
        self.assertEqual(guardian.large_file_alerts([item],None,now),[])
        old={'observed_at':(now-timedelta(days=1)).isoformat(),
             'large_files':[dict(item,bytes=28*guardian.MIB)]}
        self.assertTrue(guardian.large_file_alerts([item],old,now))
        self.assertTrue(guardian.large_file_alerts([dict(item,bytes=50*guardian.MIB)],None,now))
        self.assertTrue(guardian.large_file_alerts([dict(item,backup_verified=False)],None,now))

    def test_pagination_reads_beyond_first_page(self):
        with patch.object(guardian, 'api', side_effect=[{'items': list(range(100))}, {'items': [100]}]) as api:
            self.assertEqual(len(guardian.paged('path', 'items')), 101)
            self.assertIn('page=2', api.call_args.args[0])

    def test_only_inactivity_disabled_can_be_enabled(self):
        states = ['active', 'disabled_manually', 'disabled_inactivity', 'disabled_fork']
        workflows = [{'state': s, 'path': s, 'id': i} for i, s in enumerate(states)]
        with patch.object(guardian, 'api', side_effect=[{'state':'disabled_inactivity'}, {}, {'state':'active'}]) as api:
            guardian.repair_inactivity('a/b', workflows, False)
            api.assert_not_called()
            self.assertEqual(guardian.repair_inactivity('a/b', workflows, True), ['disabled_inactivity'])
            self.assertEqual(api.call_count, 3)
            self.assertEqual(api.call_args_list[1].args, ('repos/a/b/actions/workflows/2/enable', 'PUT'))
        self.assertEqual(workflows[2]['state'], 'active')
        workflows[2]['state']='disabled_inactivity'
        with patch.object(guardian, 'api', return_value={'state':'disabled_manually'}) as api:
            self.assertEqual(guardian.repair_inactivity('a/b', workflows, True), [])
            self.assertEqual(api.call_count, 1)
        self.assertEqual(workflows[2]['state'], 'disabled_manually')
        workflows[2]['state']='disabled_inactivity'
        with patch.object(guardian, 'api', side_effect=[{'state':'disabled_inactivity'}, {}, {'state':'disabled_inactivity'}]):
            with self.assertRaises(RuntimeError):
                guardian.repair_inactivity('a/b', workflows, True)

    def test_api_read_retry_not_write_retry(self):
        error = subprocess.CalledProcessError(1, 'gh', stderr='HTTP 503')
        with patch.object(guardian, 'gh', side_effect=[error, '{"state":"active"}']) as gh, patch.object(guardian.time, 'sleep'):
            self.assertEqual(guardian.api('path'), {'state':'active'})
            self.assertEqual(gh.call_count, 2)
        with patch.object(guardian, 'gh', side_effect=error) as gh, patch.object(guardian.time, 'sleep'):
            with self.assertRaises(subprocess.CalledProcessError):
                guardian.api('path', 'PUT')
            self.assertEqual(gh.call_count, 1)

    def test_artifacts_only_near_expiry(self):
        now = datetime.now(timezone.utc)
        artifacts = [{'id': i, 'expired': expired, 'expires_at': (now + timedelta(days=d)).isoformat()}
                     for i, d, expired in [(1, 20, False), (2, 6, False), (3, -1, True), (4, 1, False)]]
        self.assertEqual([a['id'] for a in guardian.archive_candidates(artifacts, now)], [4, 2])

    def test_corrupted_archive_cannot_be_verified(self):
        with tempfile.TemporaryDirectory() as d:
            a, b = Path(d)/'a', Path(d)/'b'
            a.write_bytes(b'original evidence'); b.write_bytes(b'truncated')
            with self.assertRaises(ValueError): guardian.verify_copy(a, b)
            b.write_bytes(a.read_bytes())
            with self.assertRaises(ValueError): guardian.verify_copy(a, b, 'sha256:wrong')
            self.assertEqual(guardian.verify_copy(a, b), guardian.sha256(a))

    def test_growth_warning_does_not_treat_decrease_as_growth(self):
        now = datetime.now(timezone.utc)
        previous = {'observed_at': (now-timedelta(days=1)).isoformat(), 'metrics': {'bytes': 10}}
        self.assertTrue(guardian.threshold_alerts({'bytes': 95}, {'bytes':100}, previous, now))
        self.assertFalse(guardian.threshold_alerts({'bytes':5}, {'bytes':100}, previous, now))

    def test_resource_samples_are_constant_size_and_keep_minima(self):
        value = {'memory_total':100, 'memory_available':60, 'disk_total':1000, 'disk_free':900}
        peak = {'rss_bytes':30, 'name':'worker', 'pid':1}
        smaller = {'rss_bytes':10, 'name':'smaller', 'pid':2}
        initial = probe.accumulate({}, value)
        self.assertIsNone(initial['max_sampled_process'])
        value.update(memory_available=20, disk_free=500, sampled_process=peak)
        previous = probe.accumulate(initial, value)
        value.update(memory_available=90, disk_free=950, sampled_process=smaller)
        result = probe.accumulate(previous, value)
        self.assertEqual(result, {
            'samples':3, 'memory_total':100, 'disk_total':1000,
            'min_memory_available':20, 'min_disk_free':500,
            'max_sampled_process':peak,
        })
        value.pop('sampled_process')
        self.assertEqual(probe.accumulate(result, value), {**result, 'samples':4})

    def test_api_error_is_not_empty_capacity(self):
        with patch.object(guardian, 'api', side_effect=subprocess.CalledProcessError(1, 'gh')):
            with self.assertRaises(subprocess.CalledProcessError): guardian.paged('path', 'items')

    def test_archive_failure_never_writes_receipt_or_deletes_original(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            calls = []
            def command(*args, **kwargs):
                calls.append(args)
                if args[:2] == ('release', 'download'):
                    dest = Path(args[args.index('--dir') + 1])
                    (dest/'artifact-1.zip').write_bytes(b'wrong')
                return ''
            def download(args, **kwargs):
                kwargs['stdout'].write(b'evidence')
            with patch.object(guardian, 'api', return_value={'id': 7}), \
                 patch.object(guardian, 'paged', return_value=[]), \
                 patch.object(guardian, 'gh', side_effect=command), \
                 patch.object(guardian.subprocess, 'run', side_effect=download):
                with self.assertRaises(ValueError):
                    guardian.preserve_artifact('a/b', {'id':1,'size_in_bytes':8}, 'head')
            uploads = [c for c in calls if c[:2] == ('release','upload')]
            self.assertEqual(len(uploads), 1)
            self.assertTrue(uploads[0][3].endswith('.zip'))
            self.assertFalse(any('DELETE' in c for c in calls))

    def test_full_audit_does_not_starve_pending_archives(self):
        now = datetime.now(timezone.utc)
        artifacts = [{'id':i,'expired':False,'expires_at':(now+timedelta(days=1)).isoformat(),
                      'size_in_bytes':20} for i in [1,2]]
        def request(path, *args):
            if path == 'repos/a/b': return {'default_branch':'main','size':1,'private':False}
            if '/commits/' in path:return {'sha':'head','commit':{'committer':{'date':now.isoformat()}}}
            if '/cache/usage' in path:return {'active_caches_size_in_bytes':0}
            raise AssertionError(path)
        def pages(path, key=None):
            if key=='artifacts':return artifacts
            return []
        old={'archives':[{'id':1,'tag':'old'}],'metrics':{},'observed_at':now.isoformat()}
        with patch.object(guardian,'api',side_effect=request), patch.object(guardian,'paged',side_effect=pages), \
             patch.object(guardian,'read_status',return_value=old), patch.object(guardian,'save_status'), \
             patch.object(guardian,'preserve_artifact',return_value={'release_tag':'new'}) as preserve:
            report=guardian.audit('a/b',True)
            self.assertEqual(report['status'],'ok')
            self.assertEqual(report['archive_pending'],0)
            self.assertEqual(preserve.call_args.args[1]['id'],2)
            self.assertEqual([a['id'] for a in report['archives']],[1,2])


    def test_capacity_archive_attempts_prioritize_and_bound(self):
        now = datetime.now(timezone.utc)
        candidates = [{"expires_at": (now + timedelta(days=1)).isoformat()}] * 100
        self.assertEqual(guardian.archive_batch_limit(candidates, now), 60)
        self.assertEqual(guardian.archive_batch_limit([], now), 20)

    def test_capacity_inventory_validates_and_reconciles(self):
        items = [{"id": 1, "size_in_bytes": 13, "key": "setup-python-Linux"},
                 {"id": 2, "size_in_bytes": 7, "key": "unclassified-secret-key"}]
        result = guardian.cache_inventory(items, 21)
        self.assertEqual(result["status"], "MEASUREMENTS_DIFFER")
        self.assertEqual(result["difference_bytes"], 1)
        self.assertEqual(result["families"]["other"]["bytes"], 7)
        self.assertNotIn("unclassified-secret-key", json.dumps(result))
        with self.assertRaises(ValueError):
            guardian.cache_inventory(items + items, 40)

    def test_capacity_archive_one_failure_does_not_starve_next(self):
        now = datetime.now(timezone.utc)
        artifacts = [{"id": i, "expired": False, "expires_at": (now+timedelta(days=1)).isoformat(),
                      "size_in_bytes": 20} for i in [1, 2]]
        def request(path, *args):
            if path == "repos/a/b": return {"default_branch": "main", "size": 1, "private": False}
            if "/commits/" in path: return {"sha": "head", "commit": {"committer": {"date": now.isoformat()}}}
            if "/cache/usage" in path: return {"active_caches_size_in_bytes": 0}
            raise AssertionError(path)
        def pages(path, key=None):
            return artifacts if key == "artifacts" else []
        with patch.object(guardian, "api", side_effect=request), patch.object(guardian, "paged", side_effect=pages), \
             patch.object(guardian, "read_status", return_value=None), patch.object(guardian, "save_status"), \
             patch.object(guardian, "preserve_artifact", side_effect=[ValueError(), {"release_tag": "new"}]) as preserve:
            report = guardian.audit("a/b", True)
        self.assertEqual(preserve.call_count, 2)
        self.assertEqual(report["archive_pending"], 1)
        self.assertEqual(report["archives"], [{"id": 2, "tag": "new"}])
        self.assertTrue(any("artifact 1:" in e for e in report["errors"]))

    def test_capacity_restore_sample_real_bytes_and_rotation(self):
        import zipfile
        now = datetime.now(timezone.utc)
        tag = "evidence-archive-0"
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            path = root / "artifact-1.zip"
            with zipfile.ZipFile(path, "w") as z: z.writestr("proof.json", "{\"ok\":true}")
            receipt = root / "artifact-1.json"
            receipt.write_text(json.dumps({"repository": "a/b", "artifact": {"id": 1}, "release_tag": tag,
                "round_trip_verified": True, "bytes": path.stat().st_size, "sha256": guardian.sha256(path)}))
            assets = [{"name": p.name, "size": p.stat().st_size, "state": "uploaded",
                       "digest": "sha256:" + guardian.sha256(p)} for p in (path, receipt)]
            pairs = guardian.archive_pairs(tag, assets)
            self.assertEqual(len(pairs), 1)
            self.assertEqual(guardian.archive_pairs("native-release", assets), [])
            def command(*args):
                name = args[args.index("--pattern") + 1]
                dest = Path(args[args.index("--dir") + 1]) / name
                dest.write_bytes((root / name).read_bytes())
            with patch.object(guardian, "gh", side_effect=command):
                result = guardian.verify_archive_sample("a/b", pairs[0], now)
                self.assertEqual(result["status"], "VERIFIED")
                path.write_bytes(b"corrupt")
                with self.assertRaises(ValueError):
                    guardian.verify_archive_sample("a/b", pairs[0], now)
            with patch.object(guardian, "verify_archive_sample", return_value=result) as verify:
                errors = []
                self.assertEqual(guardian.restore_sample("a/b", pairs, {"archive_restore": result}, now, guardian.time.monotonic(), errors)["status"], "VERIFIED")
                verify.assert_not_called()
                verify.side_effect = ValueError()
                failed = guardian.restore_sample("a/b", pairs, {"archive_restore": result}, now+timedelta(days=8), guardian.time.monotonic(), errors)
                self.assertEqual(failed["status"], "FAILED")
                self.assertTrue(errors)


    def test_outcome_conservative_classification(self):
        classify = guardian.research_outcome
        self.assertEqual(classify({"verdict": "ACCEPT"}), "source_positive_label")
        self.assertEqual(classify({"status": "DISCOVERY_PROMISING", "metrics": {"net_return": .1}}), "source_positive_label")
        self.assertEqual(classify({"outcome": "NO_DEMONSTRATED_ADVANTAGE"}), "source_negative_label")
        self.assertEqual(classify({"status": "INSUFFICIENT_EVIDENCE", "net_return": .5}), "blocked_or_inconclusive")
        self.assertEqual(classify({"verdict": "REJECT", "net_return": .2}), "mixed_review")
        self.assertEqual(classify({"metrics": {"net_pnl": 5, "return_pct": -1}}), "mixed_review")
        self.assertEqual(classify({"net_pnl": "-2"}, csv_row=True), "negative_metric_review")
        self.assertEqual(classify({"net_return": 0}), "zero_metric_review")
        self.assertIsNone(classify({"status": "SUCCESS", "drawdown": 12, "net_return": True}))
        self.assertIsNone(classify({"net_pnl": float("nan")}))

    def test_archive_outcomes_are_compact_non_destructive_and_recoverable(self):
        import zipfile
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "research.zip"
            with zipfile.ZipFile(p, "w", compression=zipfile.ZIP_DEFLATED) as z:
                z.writestr("research/result.json", json.dumps([
                    {"strategy_id": "winner-42", "verdict": "DISCOVERY_PROMISING", "formula": "protected full formula"},
                    {"strategy_id": "loser-15", "verdict": "NEGATIVE"},
                    {"strategy_id": "waiting", "status": "INSUFFICIENT_DATA", "net_return": 10},
                ]))
                z.writestr("research/forward.jsonl", '{"outcome":"FORWARD_POSITIVE"}\n')
                z.writestr("evidence/returns.csv", "strategy_id,net_return\nwin,0.3\nloss,-0.2\n")
                z.writestr("raw.bin", b"unclassified evidence")
            before = guardian.sha256(p)
            summary = guardian.research_outcome_summary(p)
            self.assertEqual(summary["counts"]["source_positive_label"], 2)
            self.assertEqual(summary["counts"]["source_negative_label"], 1)
            self.assertEqual(summary["counts"]["positive_metric_review"], 1)
            self.assertEqual(summary["counts"]["negative_metric_review"], 1)
            self.assertEqual(summary["counts"]["blocked_or_inconclusive"], 1)
            self.assertEqual(summary["coverage"], "bounded_eligible_documents")
            self.assertTrue(summary["preserve_all"])
            self.assertFalse(summary["trade_authorized"])
            self.assertNotIn("protected full formula", json.dumps(summary))
            self.assertEqual(before, guardian.sha256(p))
            with zipfile.ZipFile(p) as z:
                self.assertIn(b"protected full formula", z.read("research/result.json"))
                self.assertEqual(z.read("raw.bin"), b"unclassified evidence")

    def test_archive_outcome_partial_and_corrupt_are_not_negative_or_dropped(self):
        import zipfile
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "research.zip"
            with zipfile.ZipFile(p, "w", compression=zipfile.ZIP_DEFLATED) as z:
                z.writestr("result.json", '{"verdict":"POSITIVE"}')
                z.writestr("bad.json", "{broken")
                z.writestr("huge.json", "x" * (guardian.OUTCOME_MEMBER_BYTES + 1))
            report = guardian.research_outcome_summary(p)
            self.assertEqual(report["coverage"], "partial_or_unavailable")
            self.assertEqual(report["counts"], {"source_positive_label": 1})
            self.assertIn("document_unreadable_or_unsupported", report["limits_or_errors"])
            self.assertIn("member_budget", report["limits_or_errors"])
            with patch.object(guardian, "OUTCOME_ARCHIVE_BYTES", 1):
                limited = guardian.research_outcome_summary(p)
                self.assertEqual(limited["coverage"], "partial_or_unavailable")
                self.assertEqual(limited["counts"], {})
            p.write_bytes(b"not a zip")
            bad = guardian.research_outcome_summary(p)
            self.assertEqual(bad["coverage"], "partial_or_unavailable")
            self.assertTrue(bad["preserve_all"])
            self.assertEqual(bad["counts"], {})

    def test_archive_outcome_node_budget_does_not_claim_complete(self):
        import zipfile
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "many.zip"
            with zipfile.ZipFile(p, "w") as z:
                z.writestr("results.json", json.dumps([{"status": "POSITIVE"}] * 100))
            with patch.object(guardian, "OUTCOME_NODES", 3):
                report = guardian.research_outcome_summary(p)
            self.assertEqual(report["coverage"], "partial_or_unavailable")
            self.assertIn("node_budget", report["limits_or_errors"])
            self.assertLessEqual(report["nodes_read"], 3)


    def test_preserve_artifact_attaches_outcomes_after_verified_original(self):
        import shutil
        import zipfile
        from types import SimpleNamespace
        with tempfile.TemporaryDirectory() as d:
            source = Path(d) / "source.zip"
            with zipfile.ZipFile(source, "w") as z:
                z.writestr("strategy.json", '{"verdict":"POSITIVE","strategy_id":"proof"}')
            original = source.read_bytes()
            uploaded = {}
            def transport(*args, **kwargs):
                if args[:2] == ("release", "upload"):
                    path = Path(args[3])
                    uploaded[path.name] = path.read_bytes()
                if args[:2] == ("release", "download"):
                    name = args[args.index("--pattern") + 1]
                    dest = Path(args[args.index("--dir") + 1]) / name
                    dest.write_bytes(uploaded[name])
                return ""
            def download(*args, **kwargs):
                kwargs["stdout"].write(original)
                return SimpleNamespace(returncode=0)
            artifact = {"id": 123, "size_in_bytes": len(original)}
            with patch.object(guardian, "api", return_value={"id": 9}), \
                 patch.object(guardian, "paged", return_value=[]), \
                 patch.object(guardian, "gh", side_effect=transport), \
                 patch.object(guardian.subprocess, "run", side_effect=download):
                receipt = guardian.preserve_artifact("owner/repo", artifact, "head")
            self.assertTrue(receipt["round_trip_verified"])
            self.assertEqual(receipt["research_outcomes"]["counts"], {"source_positive_label": 1})
            self.assertEqual(uploaded["artifact-123.zip"], original)
            self.assertEqual(json.loads(uploaded["artifact-123.json"]), receipt)
            self.assertEqual(receipt["sha256"], guardian.sha256(source))

            uploaded.clear()
            with patch.object(guardian, "api", return_value={"id": 9}), \
                 patch.object(guardian, "paged", return_value=[]), \
                 patch.object(guardian, "gh", side_effect=transport), \
                 patch.object(guardian.subprocess, "run", side_effect=download), \
                 patch.object(guardian, "research_outcome_summary", side_effect=RuntimeError("test parser failure")):
                receipt = guardian.preserve_artifact("owner/repo", artifact, "head")
            self.assertTrue(receipt["round_trip_verified"])
            self.assertEqual(receipt["research_outcomes"]["coverage"], "partial_or_unavailable")
            self.assertEqual(uploaded["artifact-123.zip"], original)


class BranchTreeCacheTests(unittest.TestCase):
    def branch(self, name, pin):
        return {'name': name, 'commit': {'sha': pin}}

    def tree(self, size=26*guardian.MIB, truncated=False):
        return {'truncated':truncated,'tree':[{'path':'proof.json','sha':'c'*40,'size':size}]}

    def test_exact_pins_reuse_and_branch_names(self):
        report={}; errors=[]
        branches=[self.branch('main','a'*40),self.branch('old','b'*40)]
        with patch.object(guardian,'paged',return_value=branches),patch.object(guardian,'api',return_value=self.tree()) as read:
            expected=guardian.scan_branch_trees('owner/repo',None,report,errors)
            self.assertEqual(read.call_count,2)
            self.assertEqual(len(expected),2)
        fresh={}
        with patch.object(guardian,'paged',return_value=[self.branch('renamed','a'*40),self.branch('old','b'*40)]),patch.object(guardian,'api') as read:
            result=guardian.scan_branch_trees('owner/repo',report,fresh,errors)
            read.assert_not_called()
        self.assertEqual(result,[{**expected[0],'branch':'renamed'},expected[1]])
        self.assertEqual(fresh['branch_tree_scan']['reused'],2)

    def test_changed_pin_and_tamper(self):
        report={}; errors=[]
        with patch.object(guardian,'paged',return_value=[self.branch('main','a'*40)]),patch.object(guardian,'api',return_value=self.tree()):
            guardian.scan_branch_trees('owner/repo',None,report,errors)
        report['branch_tree_cache']['entries']['a'*40]['rows'][0]['bytes']+=1
        with patch.object(guardian,'paged',return_value=[self.branch('main','a'*40),self.branch('new','b'*40)]),patch.object(guardian,'api',return_value=self.tree()) as read:
            result=guardian.scan_branch_trees('owner/repo',report,{},errors)
            self.assertEqual(read.call_count,2)
        self.assertEqual(result[0]['bytes'],26*guardian.MIB)

    def test_truncation_not_cached(self):
        report={}; errors=[]
        with patch.object(guardian,'paged',return_value=[self.branch('main','a'*40)]),patch.object(guardian,'api',return_value=self.tree(truncated=True)):
            self.assertEqual(len(guardian.scan_branch_trees('owner/repo',None,report,errors)),1)
        self.assertEqual(report['branch_tree_cache']['entries'],{})
        self.assertEqual(errors,['tree main: truncated'])

    def test_empty_tree_and_repository_isolation(self):
        report={}; errors=[]
        with patch.object(guardian,'paged',return_value=[self.branch('main','a'*40)]),patch.object(guardian,'api',return_value=self.tree(0)):
            self.assertEqual(guardian.scan_branch_trees('owner/repo',None,report,errors),[])
        with patch.object(guardian,'paged',return_value=[self.branch('main','a'*40)]),patch.object(guardian,'api',return_value=self.tree()) as read:
            self.assertEqual(len(guardian.scan_branch_trees('owner/other',report,{},errors)),1)
            read.assert_called_once()

    def test_budget_and_duplicate_heads(self):
        report={}; errors=[]
        branches=[self.branch(str(i),f'{i:040x}') for i in range(520)] + [self.branch('duplicate','0'*40)]
        with patch.object(guardian,'paged',return_value=branches),patch.object(guardian,'api',return_value=self.tree(0)) as read:
            self.assertEqual(guardian.scan_branch_trees('owner/repo',None,report,errors),[])
            self.assertEqual(read.call_count,520)
        self.assertEqual(len(report['branch_tree_cache']['entries']),512)
        self.assertLess(len(json.dumps(report['branch_tree_cache'])),256*1024)


class CapacityForecastTests(unittest.TestCase):
    def test_sustained_growth_and_single_spike(self):
        t=datetime(2026,12,11,tzinfo=timezone.utc)
        old=None
        for i,v in enumerate((100,110,120,130,300)):
            now=t+timedelta(days=i)
            h=guardian.capacity_forecast({'cache_bytes':v},{'cache_bytes':400},old,now)
            old={'observed_at':now.isoformat(),'metrics':{'cache_bytes':v},'capacity_history':h}
        f=h['forecasts']['cache_bytes']
        self.assertEqual(f['median_growth_bytes_per_day'],10)
        self.assertEqual(f['stress_growth_bytes_per_day'],170)
        self.assertEqual(f['days_to_warning_budget'],10)
        self.assertEqual(f['projected_bytes']['7'],{'baseline':370,'stress':1490})

    def test_bound_and_no_missing_data_as_zero(self):
        t=datetime(2026,12,11,tzinfo=timezone.utc); old=None
        for i in range(50):
            now=t+timedelta(days=i)
            v={'cache_bytes':i} if i!=49 else {}
            h=guardian.capacity_forecast(v,{'cache_bytes':400},old,now)
            old={'observed_at':now.isoformat(),'metrics':v,'capacity_history':h}
        self.assertLessEqual(len(h['samples']),32)
        self.assertNotIn('cache_bytes',h['forecasts'])

    def test_invalid_prior_and_same_day(self):
        t=datetime(2026,12,11,tzinfo=timezone.utc)
        old={'observed_at':t.isoformat(),'metrics':{'cache_bytes':50},'capacity_history':{'schema':1,'samples':[None,{'observed_at':(t+timedelta(days=2)).isoformat(),'metrics':{'cache_bytes':999}}]}}
        h=guardian.capacity_forecast({'cache_bytes':60},{'cache_bytes':100},old,t+timedelta(hours=1))
        self.assertEqual(len(h['samples']),1)
        self.assertEqual(h['forecasts']['cache_bytes']['basis'],'INSUFFICIENT_HISTORY')

    def test_no_growth_is_not_infinite_capacity(self):
        t=datetime(2026,12,11,tzinfo=timezone.utc);old=None
        for i in range(4):
            now=t+timedelta(days=i);v={'cache_bytes':100-i}
            h=guardian.capacity_forecast(v,{'cache_bytes':200},old,now)
            old={'observed_at':now.isoformat(),'metrics':v,'capacity_history':h}
        self.assertIsNone(h['forecasts']['cache_bytes']['days_to_warning_budget'])
        self.assertEqual(h['forecasts']['cache_bytes']['median_growth_bytes_per_day'],0)

    def test_seven_day_drain_uses_existing_ceiling(self):
        now=datetime(2026,12,11,tzinfo=timezone.utc)
        for count,days,expected in ((28,6,28),(100,7,60),(100,10,20),(5,6,20)):
            rows=[{'expires_at':(now+timedelta(days=days)).isoformat()}]*count
            self.assertEqual(guardian.archive_batch_limit(rows,now),expected)


class RecoveryTreeCapacityTests(unittest.TestCase):
    def test_capacity_is_not_sum_of_duplicate_branches(self):
        tree={'truncated':False,'tree':[
            {'type':'blob','path':'recovery-evidence/receipts/a.json.gz','size':17,'sha':'c'*40},
            {'type':'blob','path':'recovery-evidence/progress.json','size':11,'sha':'d'*40},
            {'type':'blob','path':'lab/strategy_recovery.py','size':100,'sha':'e'*40}]}
        branches=[{'name':'strategy-recovery-state','commit':{'sha':'a'*40}},
                  {'name':'old-copy','commit':{'sha':'a'*40}}]
        out={};errors=[]
        with patch.object(guardian,'paged',return_value=branches),patch.object(guardian,'api',return_value=tree) as read:
            guardian.scan_branch_trees('owner/repo',None,out,errors)
            self.assertEqual(read.call_count,1)
        self.assertEqual(out['recovery_tree_capacity']['max_branch_bytes'],28)
        self.assertEqual(out['recovery_tree_capacity']['max_file_bytes'],17)
        self.assertEqual(out['recovery_tree_capacity']['branches_with_evidence'],2)
        self.assertEqual(out['recovery_tree_capacity']['largest_branches'][0]['compressed_bytes'],17)
        again={}
        with patch.object(guardian,'paged',return_value=branches),patch.object(guardian,'api') as read:
            guardian.scan_branch_trees('owner/repo',out,again,errors)
            read.assert_not_called()
        self.assertEqual(out['recovery_tree_capacity'],again['recovery_tree_capacity'])



class ReleaseInventoryCompletenessTests(unittest.TestCase):
    def test_partial_release_inventory_never_enters_forecast(self):
        now = datetime.now(timezone.utc)
        def request(path, *args):
            if path == 'repos/a/b':
                return {'default_branch':'main','size':1,'private':False}
            if '/commits/' in path:
                return {'sha':'head','commit':{'committer':{'date':now.isoformat()}}}
            if '/cache/usage' in path:
                return {'active_caches_size_in_bytes':0}
            raise AssertionError(path)
        def pages(path, key=None):
            if path == 'repos/a/b/releases':
                return [{'id':1,'tag_name':'one'},{'id':2,'tag_name':'two'}]
            if path.endswith('/1/assets'):
                return [{'size':123,'name':'data.bin'}]
            if path.endswith('/2/assets'):
                raise RuntimeError('interrupted inventory')
            return []
        with patch.object(guardian,'api',side_effect=request), patch.object(guardian,'paged',side_effect=pages), patch.object(guardian,'read_status',return_value=None):
            report=guardian.audit('a/b',False)
        self.assertEqual(report['release_inventory_status'],'INCOMPLETE')
        self.assertNotIn('release_asset_bytes',report['metrics'])
        self.assertNotIn('release_asset_bytes',report['capacity_history']['forecasts'])
        self.assertTrue(all('release_asset_bytes' not in x['metrics'] for x in report['capacity_history']['samples']))

    def test_legacy_release_series_rebuilt_without_losing_other_metrics(self):
        now=datetime(2026,12,13,tzinfo=timezone.utc)
        old={'observed_at':(now-timedelta(days=1)).isoformat(),'metrics':{'release_asset_bytes':1,'cache_bytes':5}}
        h=guardian.capacity_forecast({'release_asset_bytes':100,'cache_bytes':6},{'cache_bytes':400},old,now)
        self.assertEqual(h['forecasts']['release_asset_bytes']['samples'],1)
        self.assertEqual(h['forecasts']['cache_bytes']['samples'],2)
        old={'observed_at':now.isoformat(),'metrics':{'release_asset_bytes':100,'cache_bytes':6},'capacity_history':h}
        h=guardian.capacity_forecast({'release_asset_bytes':110,'cache_bytes':7},{'cache_bytes':400},old,now+timedelta(days=1))
        self.assertEqual(h['forecasts']['release_asset_bytes']['samples'],2)



class ArchiveCoverageBudgetTests(unittest.TestCase):
    def test_large_archives_participate_and_disk_pressure_defers_without_download(self):
        now=datetime.now(timezone.utc)
        tag='evidence-archive-0'
        assets=[{'name':'artifact-1.zip','state':'uploaded','size':128*guardian.MIB},
                {'name':'artifact-1.json','state':'uploaded','size':100}]
        pairs=guardian.archive_pairs(tag,assets)
        self.assertEqual(len(pairs),1)
        from types import SimpleNamespace
        with patch.object(guardian.shutil,'disk_usage',return_value=SimpleNamespace(total=10*guardian.GIB,free=guardian.GIB)),patch.object(guardian,'verify_archive_sample') as verify:
            r=guardian.restore_sample('a/b',pairs,None,now,guardian.time.monotonic(),[])
            self.assertEqual(r['status'],'DEFERRED_DISK_BUDGET')
            self.assertEqual(r['artifact_id'],1)
            verify.assert_not_called()
        many=[{**pairs[0],'artifact_id':i} for i in range(60)]
        old={'status':'VERIFIED','artifact_id':1,'verified_at':(now-timedelta(days=2)).isoformat()}
        with patch.object(guardian.shutil,'disk_usage',return_value=SimpleNamespace(total=10*guardian.GIB,free=8*guardian.GIB)),patch.object(guardian,'verify_archive_sample',return_value={'status':'VERIFIED','artifact_id':2}) as verify:
            r=guardian.restore_sample('a/b',many,{'archive_restore':old},now,guardian.time.monotonic(),[])
            self.assertEqual(r['sample_interval_days'],1)
            self.assertEqual(r['nominal_sweep_days'],60)
            self.assertEqual(verify.call_args.args[1]['artifact_id'],2)


class ArchiveSelfHealingTests(unittest.TestCase):
    def test_transient_read_retry_clears_partial_and_never_retries_auth(self):
        with tempfile.TemporaryDirectory() as d:
            root=Path(d);target=root/'proof.zip'
            def download(*args):
                self.assertFalse(target.exists())
                target.write_bytes(b'partial')
                if command.call_count==1:
                    raise subprocess.CalledProcessError(1,'gh',stderr='HTTP 503')
                target.write_bytes(b'exact')
                return ''
            with patch.object(guardian,'gh',side_effect=download) as command,patch.object(guardian.time,'sleep'):
                guardian.release_download('owner/repo','tag','proof.zip',root)
                self.assertEqual(command.call_count,2)
                self.assertEqual(target.read_bytes(),b'exact')
            target.unlink()
            with patch.object(guardian,'gh',side_effect=subprocess.CalledProcessError(1,'gh',stderr='HTTP 403')) as command:
                with self.assertRaises(subprocess.CalledProcessError):
                    guardian.release_download('owner/repo','tag','proof.zip',root)
                self.assertEqual(command.call_count,1)
    def test_disk_preflight_preserves_headroom(self):
        from types import SimpleNamespace
        with patch.object(guardian.shutil,'disk_usage',return_value=SimpleNamespace(total=10*guardian.GIB,free=2*guardian.GIB)):
            self.assertTrue(guardian.archive_disk_ready('.',100*guardian.MIB))
            self.assertFalse(guardian.archive_disk_ready('.',512*guardian.MIB))
            self.assertTrue(guardian.archive_disk_ready('.',512*guardian.MIB,copies=1))
    def test_existing_receipt_without_remote_digest_requires_exact_readback(self):
        import hashlib
        raw=b'evidence';sha=hashlib.sha256(raw).hexdigest();tag='evidence-archive-0'
        receipt={'repository':'a/b','artifact':{'id':1},'release_tag':tag,'round_trip_verified':True,'bytes':len(raw),'sha256':sha}
        assets=[{'name':'artifact-1.zip','state':'uploaded','size':len(raw)},{'name':'artifact-1.json','state':'uploaded','size':100}]
        def read(repo,tag,name,root):
            (Path(root)/name).write_bytes(json.dumps(receipt).encode() if name.endswith('.json') else b'corrupt!')
        with patch.object(guardian,'api',return_value={'id':1}),patch.object(guardian,'paged',return_value=assets),patch.object(guardian,'release_download',side_effect=read),patch.object(guardian,'archive_disk_ready',return_value=True):
            with self.assertRaisesRegex(ValueError,'readback mismatch'):
                guardian.preserve_artifact('a/b',{'id':1,'size_in_bytes':len(raw)},'head')

class VerifiedWorkflowRepairTests(unittest.TestCase):
    def test_ambiguous_enable_reconciled_without_second_write(self):
        workflows=[{"id":1,"path":"one.yml","state":"disabled_inactivity"}]
        receipts=[];errors=[]
        with patch.object(guardian,"api",side_effect=[
            {"state":"disabled_inactivity"},subprocess.TimeoutExpired("gh",120),
            {"state":"active"}]) as api:
            self.assertEqual(guardian.repair_inactivity("a/b",workflows,True,errors=errors,receipts=receipts),["one.yml"])
            self.assertEqual(sum(len(x.args)>1 for x in api.call_args_list),1)
        self.assertEqual(workflows[0]["state"],"active")
        self.assertTrue(receipts[0]["ambiguous_write_reconciled"])
        self.assertEqual(errors,[])
    def test_one_failure_does_not_starve_other_repairs(self):
        workflows=[{"id":i,"path":str(i),"state":"disabled_inactivity"} for i in (1,2,3)]
        errors=[];receipts=[]
        with patch.object(guardian,"api",side_effect=[
            {"state":"disabled_inactivity"},subprocess.CalledProcessError(1,"gh",stderr="HTTP 403"),
            {"state":"disabled_manually"},
            {"state":"disabled_inactivity"},{},{"state":"active"}]) as api:
            self.assertEqual(guardian.repair_inactivity("a/b",workflows,True,errors=errors,receipts=receipts),["3"])
        self.assertEqual(len(errors),1)
        self.assertEqual([x["state"] for x in workflows],["disabled_inactivity","disabled_manually","active"])
        self.assertEqual([x["status"] for x in receipts],["REPAIR_UNVERIFIED","VERIFIED_ACTIVE"])

class ArchiveFairRetryTests(unittest.TestCase):
    def test_bad_pair_cannot_starve_sweep_and_failure_stays_visible(self):
        from types import SimpleNamespace
        now=datetime(2026,12,13,tzinfo=timezone.utc)
        candidates=[{"artifact_id":i,"tag":"evidence-archive-0",
                     "zip":{"size":100},"receipt":{"size":10}} for i in (1,2,3)]
        attempts=[]
        def verify(repo,candidate,stamp):
            aid=candidate["artifact_id"];attempts.append(aid)
            if aid==1:raise ValueError("corrupt")
            return {"status":"VERIFIED","artifact_id":aid,"verified_at":stamp.isoformat()}
        old=None
        with patch.object(guardian.shutil,"disk_usage",return_value=SimpleNamespace(total=10*guardian.GIB,free=8*guardian.GIB)),patch.object(guardian,"verify_archive_sample",side_effect=verify):
            for day in range(5):
                errors=[]
                result=guardian.restore_sample("a/b",candidates,old,now+timedelta(days=day),guardian.time.monotonic(),errors)
                self.assertEqual(result["unresolved_failed_count"],1)
                self.assertTrue(errors)
                old={"archive_restore":result}
            self.assertEqual(attempts,[1,1,2,1,3])
            self.assertEqual(result["sweep_cursor"],3)
            self.assertEqual(result["pending"]["1"]["status"],"FAILED")
    def test_retry_success_clears_only_verified_failure(self):
        from types import SimpleNamespace
        now=datetime(2026,12,13,tzinfo=timezone.utc)
        c={"artifact_id":1,"tag":"evidence-archive-0","zip":{"size":100},"receipt":{"size":10}}
        old={"archive_restore":{"artifact_id":1,"status":"FAILED","sweep_cursor":1,
            "pending":{"1":{"status":"FAILED","attempted_at":""},"99":{"status":"FAILED","attempted_at":""}}}}
        with patch.object(guardian.shutil,"disk_usage",return_value=SimpleNamespace(total=10*guardian.GIB,free=8*guardian.GIB)),patch.object(guardian,"verify_archive_sample",return_value={"status":"VERIFIED","verified_at":now.isoformat()}):
            errors=[]
            result=guardian.restore_sample("a/b",[c],old,now,guardian.time.monotonic(),errors)
        self.assertNotIn("1",result["pending"])
        self.assertIn("99",result["pending"])
        self.assertEqual(result["unresolved_failed_count"],1)
        self.assertTrue(errors)

    def test_missing_inventory_does_not_clear_unresolved_failure(self):
        now=datetime(2026,12,13,tzinfo=timezone.utc)
        errors=[]
        old={"archive_restore":{"artifact_id":1,"status":"FAILED"}}
        result=guardian.restore_sample("a/b",[],old,now,guardian.time.monotonic(),errors)
        self.assertEqual(result["status"],"NO_ELIGIBLE_PENDING_VERIFICATION")
        self.assertEqual(result["unresolved_failed_count"],1)
        self.assertIn("1",result["pending"])
        self.assertTrue(errors)


class NativeEvidenceHealthTests(unittest.TestCase):
    def test_receipt_revisions_and_clock_regression_are_not_new_evidence(self):
        now=datetime(2026,12,14,12,tzinfo=timezone.utc)
        data={"asof_utc":now.isoformat(),"status":"RESEARCH_ONLY_NO_NEW_OFFICIAL_LAB_APPROVAL","total_evidence_events":100}
        def read(d,p):
            return patch.object(guardian,"native_read_blob",return_value=(json.dumps(d).encode(),p))
        with read(data,"a"*40):
            first=guardian.native_evidence_health("owner/quant_superlab","main",None,now,guardian.time.monotonic())
        self.assertFalse(first["new_independent_evidence_proven"])
        with read(dict(data,total_evidence_events=110),"b"*40):
            revised=guardian.native_evidence_health("owner/quant_superlab","main",{"native_evidence_health":first},now,guardian.time.monotonic())
        self.assertEqual(revised["publication_progress"],"SAME_CLOCK_REVISED_RECEIPT")
        self.assertNotEqual(first["receipt_identity"],revised["receipt_identity"])
        self.assertFalse(revised["cross_repo_trial_count_verified"])
        with read(dict(data,asof_utc=(now-timedelta(hours=1)).isoformat()),"c"*40):
            regressed=guardian.native_evidence_health("owner/quant_superlab","main",{"native_evidence_health":revised},now,guardian.time.monotonic())
        self.assertEqual(regressed["status"],"RECEIPT_CLOCK_REGRESSION")
        self.assertEqual(regressed["last_verified"],revised["last_verified"])
        self.assertEqual(regressed["counter_deltas"],{})
        with read(dict(data,total_evidence_events=110),"b"*40):
            again=guardian.native_evidence_health("owner/quant_superlab","main",{"native_evidence_health":regressed},now,guardian.time.monotonic())
        self.assertEqual(again["publication_progress"],"UNCHANGED_RECEIPT")
        self.assertEqual(again["receipt_identity"],revised["receipt_identity"])

    def test_verified_blob_identity_and_read_only(self):
        raw=b'{"asof_utc":"2026-12-13T12:00:00+00:00","total_evidence_events":2}'
        import hashlib,base64
        sha=hashlib.sha1(f"blob {len(raw)}\0".encode()+raw).hexdigest()
        meta={"size":len(raw),"sha":sha,"encoding":"base64","content":base64.b64encode(raw).decode()}
        with patch.object(guardian,"api",return_value=meta) as read:
            self.assertEqual(guardian.native_read_blob("a/b","state","latest.json"),(raw,sha))
            self.assertEqual(read.call_count,1)
        with patch.object(guardian,"api",return_value={**meta,"sha":"0"*40}):
            with self.assertRaises(ValueError):guardian.native_read_blob("a/b","state","latest.json")

    def test_native_git_blob_uses_real_git_object_identity(self):
        import base64
        raw=b"hello\n"
        pin="ce013625030ba8dba906f756967f9e9ca394464a"
        meta={"size":6,"sha":pin,"encoding":"base64","content":base64.b64encode(raw).decode()}
        with patch.object(guardian,"api",return_value=meta):
            self.assertEqual(guardian.native_read_blob("a/b","main","hello.txt"),(raw,pin))

    def test_fresh_not_proof_of_research_effectiveness(self):
        now=datetime(2026,12,13,12,tzinfo=timezone.utc)
        data={"asof_utc":now.isoformat(),"status":"RESEARCH_ONLY_NO_NEW_OFFICIAL_LAB_APPROVAL",
              "total_evidence_events":0,"new_lab_accepts":0}
        with patch.object(guardian,"native_read_blob",return_value=(json.dumps(data).encode(),"a"*40)):
            result=guardian.native_evidence_health("owner/quant_superlab","main",None,now,guardian.time.monotonic())
            self.assertEqual(result["status"],"FRESH_RECEIPT")
            self.assertFalse(result["research_effectiveness_verified"])
            self.assertEqual(result["source_counts"]["total_evidence_events"],0)
            again=guardian.native_evidence_health("owner/quant_superlab","main",{"native_evidence_health":result},now,guardian.time.monotonic())
            self.assertEqual(again["publication_progress"],"UNCHANGED_RECEIPT")
            stale=guardian.native_contract_receipt("owner/quant_superlab","main",now+timedelta(hours=13))
            self.assertEqual(stale["status"],"STALE_RECEIPT")

    def test_federal_source_failure_is_not_green(self):
        now=datetime(2026,12,13,12,tzinfo=timezone.utc)
        data={"ok":False,"last_attempt_utc":now.isoformat(),"error":"untrusted secret detail"}
        with patch.object(guardian,"native_read_blob",return_value=(json.dumps(data).encode(),"a"*40)):
            row=guardian.native_contract_receipt("owner/federal-incentive-radar","main",now)
        self.assertEqual(row["status"],"SOURCE_REPORTED_FAILURE")
        self.assertNotIn("untrusted",json.dumps(row))

    def test_missing_native_receipt_retains_prior_verification(self):
        now=datetime(2026,12,13,12,tzinfo=timezone.utc)
        prior={"receipt_pin":"a"*40,"observed_at":now.isoformat()}
        with patch.object(guardian,"native_contract_receipt",side_effect=ValueError("private detail")):
            row=guardian.native_evidence_health("owner/bist_scanner","main",{"native_evidence_health":{"last_verified":prior}},now,guardian.time.monotonic())
        self.assertEqual(row["status"],"UNVERIFIED")
        self.assertEqual(row["last_verified"],prior)
        self.assertFalse(row["research_effectiveness_verified"])



class PreventiveCapacityTests(unittest.TestCase):
    def test_long_scenarios_and_no_quota_or_destructive_claim(self):
        now=datetime(2026,12,13,tzinfo=timezone.utc)
        previous={"capacity_history":{"schema":1,"release_inventory_version":1,
            "samples":[{"observed_at":(now-timedelta(days=i)).isoformat(),
                         "metrics":{"repository_bytes":100-i*10}} for i in (4,3,2,1)]}}
        h=guardian.capacity_forecast({"repository_bytes":100},{"repository_bytes":200},previous,now)
        row=h["forecasts"]["repository_bytes"]
        self.assertEqual(row["projected_bytes"]["1825"]["baseline"],18350)
        self.assertEqual(row["days_to_warning_budget"],10.)
        plan=guardian.preventive_capacity_plan(h)
        self.assertEqual(plan["items"]["repository_bytes"]["priority"],"BASELINE_WITHIN_30_DAYS")
        self.assertFalse(plan["account_quota_verified"])
        self.assertFalse(plan["items"]["repository_bytes"]["destructive_action_authorized"])

    def test_missing_or_unmeasured_forecasts_do_not_trigger_action(self):
        result=guardian.preventive_capacity_plan({"forecasts":{"repository_bytes":{"basis":"INSUFFICIENT_HISTORY"}}})
        self.assertFalse(result["items"])

class ByteAwareArchivePlanTests(unittest.TestCase):
    def test_large_files_trigger_earlier_preservation_without_count_pressure(self):
        now=datetime(2026,12,14,tzinfo=timezone.utc)
        rows=[{"id":i,"expired":False,"expires_at":(now+timedelta(days=10)).isoformat(),
               "size_in_bytes":400*guardian.MIB} for i in range(2)]
        previous={"observed_at":(now-timedelta(days=1)).isoformat(),"archive_plan":{
            "applied":True,"completed":20,"pending_selected":1,
            "completed_bytes":32*guardian.MIB,"pending_selected_bytes":100*guardian.MIB}}
        selected,plan=guardian.predictive_archive_plan(rows,set(),previous,now)
        self.assertEqual(len(selected),2)
        self.assertEqual(plan["projected_shortfall_before_action"],0)
        self.assertGreater(plan["projected_byte_shortfall_before_action"],0)
        self.assertEqual(plan["byte_service_basis"],"OBSERVED_BACKLOG_SERVICE")
        self.assertEqual(plan["selected_bytes"],800*guardian.MIB)
        self.assertEqual(guardian.predictive_archive_plan(rows,{0,1},previous,now)[0],[])

    def test_unknown_byte_size_does_not_invent_zero_service(self):
        now=datetime(2026,12,14,tzinfo=timezone.utc)
        rows=[{"id":1,"expired":False,"expires_at":(now+timedelta(days=1)).isoformat()}]
        selected,plan=guardian.predictive_archive_plan(rows,set(),None,now)
        self.assertEqual(len(selected),1)
        self.assertIsNone(plan["selected_bytes"])
        self.assertEqual(plan["byte_service_basis"],"UNKNOWN_SIZE")


if __name__ == '__main__':
    unittest.main()
