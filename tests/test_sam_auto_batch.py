"""Cover changing resource budgets without stressing the user's hardware."""

from contextlib import nullcontext
import importlib.util
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


@unittest.skipUnless(importlib.util.find_spec("torch"), "requires the inference runtime")
class SAMAutoBatchTest(unittest.TestCase):
    def setUp(self):
        import torch
        from flowhmr.utils import sam_batch
        self.sam = sam_batch
        self.mib = sam_batch.MIB
        with patch.object(sam_batch.sys, "platform", "linux"):
            self.planner = sam_batch.SAMBatchPlanner(torch.device("cuda:0"), 6 * self.mib)

    def test_batch_grows_from_observed_work_and_shrinks_for_either_resource(self):
        planner = self.planner
        memory = self.sam._Memory(ram_free=8000 * self.mib, ram_room=6000 * self.mib,
                                  vram_room=7000 * self.mib, process_ram=0, process_ram_peak=0)
        work = lambda n: 2 * n
        self.assertEqual(planner.choose(memory, 100, 0, work), 1)

        # A whole warm task has sustained several small batches. A 16 GiB
        # card with more headroom can use batches above the old five-frame cap.
        planner.last_good = 5
        planner.seen_hands = True
        planner.vram_per_crop = 350 * self.mib
        self.assertEqual(planner.choose(memory, 100, 0, work), 7)
        memory.vram_room = 1900 * self.mib
        self.assertEqual(planner.choose(memory, 100, 0, work), 2)
        memory.vram_room = 7000 * self.mib
        memory.ram_room = 75 * self.mib
        self.assertEqual(planner.choose(memory, 100, 0, work), 2)
        self.assertEqual(planner.choose(memory, 100, 30 * self.mib, work), 1)
        with self.assertRaises(self.sam.SAMMemoryError) as error:
            planner.choose(memory, 100, 70 * self.mib, work)
        self.assertEqual(error.exception.resource, "ram")

    def test_peak_from_body_only_limits_later_sparse_batches(self):
        planner = self.planner
        memory = self.sam._Memory(ram_free=8000 * self.mib, ram_room=6000 * self.mib,
                                  vram_room=2000 * self.mib, process_ram=0, process_ram_peak=0)
        with patch.object(self.sam.torch.cuda, "max_memory_allocated", return_value=700 * self.mib), \
                patch.object(self.sam.torch.cuda, "max_memory_reserved", return_value=720 * self.mib):
            planner.observe(memory, memory, 1, 0)
        self.assertEqual(planner.choose(memory, 100, 0, lambda n: 0), 2)
        planner.last_good = 10
        planner.seen_hands = True
        self.assertEqual(planner.choose(memory, 100, 0, lambda n: 2), 2)
        memory.vram_room = 899 * self.mib
        with self.assertRaises(self.sam.SAMMemoryError) as error:
            planner.choose(memory, 100, 0, lambda n: 0)
        self.assertEqual(error.exception.resource, "vram")

    def test_driver_budget_and_commit_are_independent_limits(self):
        planner = self.planner
        mib = self.mib
        planner.driver = SimpleNamespace(local=lambda: (9000 * mib, 7000 * mib))
        with patch.object(self.sam, "system_memory", return_value=(5000 * mib, 32000 * mib)), \
                patch.object(self.sam.torch.cuda, "mem_get_info", return_value=(10600 * mib, 16384 * mib)), \
                patch.object(self.sam.torch.cuda, "memory_allocated", return_value=5000 * mib), \
                patch.object(self.sam.torch.cuda, "memory_reserved", return_value=5200 * mib):
            memory = planner.snapshot()
        self.assertLess(memory.vram_room, 1000 * mib)
        self.assertLess(memory.ram_room, 4000 * mib)

    def test_quota_and_non_releasable_blocks_limit_a_large_card(self):
        acc, mib = self.planner.accelerator, self.mib
        with (patch.object(acc, "is_initialized", return_value=True),
              patch.object(acc, "mem_get_info", return_value=(28000 * mib, 32768 * mib)),
              patch.object(acc, "memory_allocated", return_value=2000 * mib),
              patch.object(acc, "memory_reserved", return_value=3000 * mib),
              patch.object(acc, "memory_stats", return_value={"inactive_split_bytes.all.current": 600 * mib}),
              patch.object(acc, "get_per_process_memory_fraction", return_value=0.125, create=True),
              patch.object(acc, "get_device_properties", return_value=SimpleNamespace(total_memory=32768 * mib))):
            memory = self.planner.snapshot()
        self.assertEqual(memory.allocator_limit, 4096 * mib)
        self.assertEqual(memory.reusable, 400 * mib)
        self.assertEqual(memory.vram_room, (4096 - 3000 + 400 - 768) * mib)

    def test_live_stats_clear_a_removed_quota_and_unreported_budget(self):
        planner = self.planner
        memory = self.sam._Memory(0, 0, 0, 0, allocator_limit=3072 * self.mib, reserved=2000 * self.mib)
        planner.record(1, memory, succeeded=True)
        self.assertEqual(planner.info["allocator_free_mib"], 1072)
        memory.allocator_limit = 0
        planner.record(2, memory, succeeded=True)
        self.assertNotIn("allocator_limit_mib", planner.info)
        self.assertNotIn("allocator_free_mib", planner.info)
        memory.vram_unreported = True
        planner.record(1, memory, succeeded=True)
        self.assertNotIn("free_mib", planner.info)
        self.assertNotIn("driver_free_mib", planner.info)
        self.assertEqual(planner.info["max_batch"], 2)

    def test_another_process_does_not_inflate_future_per_frame_cost(self):
        planner, mib = self.planner, self.mib
        before = self.sam._Memory(0, 6000 * mib, 0, 0, vram_free=6000 * mib)
        after = self.sam._Memory(0, 6000 * mib, 0, 0, vram_free=2000 * mib, vram_room=1100 * mib)
        with (patch.object(planner.accelerator, "max_memory_allocated", return_value=250 * mib),
              patch.object(planner.accelerator, "max_memory_reserved", return_value=300 * mib)):
            planner.observe(before, after, 1, 2)
        self.assertEqual(planner.vram_per_crop, 150 * mib)
        self.assertEqual(planner.choose(after, 10, 0, lambda n: 2 * n), 2)

    def test_lazy_encoder_is_not_counted_again_as_a_per_frame_cost(self):
        planner, mib = self.planner, self.mib
        before = self.sam._Memory(0, 6000 * mib, 0, 0)
        after = self.sam._Memory(0, 6000 * mib, 0, 0, allocated=1600 * mib, vram_room=550 * mib)
        with (patch.object(planner.accelerator, "max_memory_allocated", return_value=1800 * mib),
              patch.object(planner.accelerator, "max_memory_reserved", return_value=1840 * mib)):
            planner.observe(before, after, 1, 0)
        self.assertEqual(planner.vram_per_frame, 240 * mib)
        self.assertEqual(planner.choose(after, 10, 0, lambda n: 0), 1)

    def test_first_driver_workspace_does_not_block_the_second_frame(self):
        planner, mib = self.planner, self.mib
        planner.low_memory = True
        before = self.sam._Memory(0, 6000 * mib, 0, 0, driver_budget=3000 * mib, driver_usage=1900 * mib)
        after = self.sam._Memory(0, 6000 * mib, 0, 0, driver_budget=3000 * mib, driver_usage=2200 * mib,
                                 vram_room=354 * mib)
        with (patch.object(planner.accelerator, "max_memory_allocated", return_value=119 * mib),
              patch.object(planner.accelerator, "max_memory_reserved", return_value=158 * mib)):
            planner.observe(before, after, 1, 1)
        self.assertEqual(planner.choose(after, 10, 0, lambda n: n), 1)

    def test_streamed_blocks_preserve_outputs_and_restore_original_modules(self):
        import torch
        from flowhmr.utils.sam_placement import SAMPlacement

        model = torch.nn.Module()
        model.backbone = torch.nn.Module()
        encoder = model.backbone.encoder = torch.nn.Module()
        blocks = encoder.blocks = torch.nn.ModuleList([torch.nn.Linear(3, 3), torch.nn.BatchNorm1d(3)])
        model.eval()
        x = torch.arange(6, dtype=torch.float).reshape(2, 3)
        expected = blocks[1](blocks[0](x))
        placement = SAMPlacement(model, torch.device("cpu"))
        with patch.object(self.planner, "release_cache"):
            self.assertTrue(placement.stream(self.planner))
            self.assertFalse(placement.stream(self.planner))
            self.assertIsNot(encoder.blocks, blocks)
            with torch.no_grad():
                actual = encoder.blocks[1](encoder.blocks[0](x))
            torch.testing.assert_close(actual, expected, atol=0, rtol=0)
            placement.restore()
        self.assertIs(encoder.blocks, blocks)
        self.assertFalse(placement.streaming)

    def test_preflight_rejects_unsafe_transfer_and_retries_only_vram_failures(self):
        import torch
        from flowhmr.utils import sam_placement

        model = torch.nn.Module()
        model.backbone = torch.nn.Module()
        model.backbone.encoder = torch.nn.Module()
        model.backbone.encoder.blocks = torch.nn.ModuleList([torch.nn.Linear(3, 3)])
        placement = sam_placement.SAMPlacement(model, torch.device("cuda:0"))
        planner = self.planner
        with (patch.object(sam_placement, "SAMBatchPlanner", return_value=planner),
              patch.object(planner, "before_batch") as snapshot,
              patch.object(planner, "release_cache"),
              patch.object(model, "to") as move):
            snapshot.return_value.vram_room = 128 * self.mib
            with self.assertRaises(self.sam.SAMMemoryError):
                placement.load()
            move.assert_not_called()
            snapshot.return_value.vram_room = 3000 * self.mib
            move.side_effect = RuntimeError("unexpected shape")
            with self.assertRaisesRegex(RuntimeError, "unexpected shape"):
                placement.load()
            self.assertFalse(placement.streaming)
            move.reset_mock()
            move.side_effect = [torch.cuda.OutOfMemoryError("partial move"), None, None]
            placement.load()
            self.assertEqual([str(c.args[0]) for c in move.call_args_list], ["cuda:0", "cpu", "cuda:0"])
            self.assertTrue(placement.streaming)
            placement.restore()
            planner.shared_gpu = True
            self.assertFalse(placement.stream(planner))

    def test_resident_pressure_parks_once_before_streaming_and_repacking(self):
        import torch
        from flowhmr.utils.sam_placement import SAMPlacement

        planner = self.planner
        model = torch.nn.Module()
        model.backbone = torch.nn.Module()
        encoder = model.backbone.encoder = torch.nn.Module()
        encoder.blocks = original = torch.nn.ModuleList([torch.nn.Linear(2, 2)])
        park = Mock()
        placement = SAMPlacement(model, planner.device, park_inactive=park)
        memory = self.sam._Memory(0, 0, 0, 0, vram_room=180*self.mib, fragmented=156*self.mib)
        recovered = self.sam._Memory(0, 0, 0, 0, vram_room=336*self.mib)
        with (patch.object(planner, "release_cache"), patch.object(model, "to") as move,
              patch.object(planner, "before_batch", side_effect=[memory, recovered]),
              patch("flowhmr.utils.sam_placement.require_inference_ram")):
            self.assertTrue(planner.stream_weights(placement))
            self.assertFalse(placement.streaming)
            self.assertTrue(planner.info["parked_inactive"])
            self.assertTrue(planner.stream_weights(placement))
            self.assertTrue(placement.streaming)
            self.assertTrue(planner.stream_weights(placement))
            self.assertTrue(planner.info["repacked"])
            self.assertFalse(planner.stream_weights(placement))
            self.assertEqual([str(c.args[0]) for c in move.call_args_list], ["cpu", "cuda:0"])
            park.assert_called_once_with()
            placement.restore()
            self.assertIs(encoder.blocks, original)

    def test_no_repack_when_even_defragmented_budget_cannot_fit(self):
        import torch
        from flowhmr.utils.sam_placement import SAMPlacement
        model = torch.nn.Module()
        placement = SAMPlacement(model, self.planner.device)
        placement.original = torch.nn.ModuleList([torch.nn.Linear(3, 3)])
        memory = self.sam._Memory(0, 0, 0, 0, vram_room=-100*self.mib, fragmented=150*self.mib)
        with patch.object(self.planner, "before_batch", return_value=memory), patch.object(model, "to") as move:
            self.assertFalse(self.planner.stream_weights(placement))
            move.assert_not_called()

    def test_squeezed_budget_is_rechecked_after_releasing_cache(self):
        planner = self.planner
        mib = self.mib
        squeezed = self.sam._Memory(8000 * mib, 6000 * mib, 0, 0,
                                    vram_room=600 * mib, allocated=4000 * mib, reserved=5000 * mib)
        after_release = self.sam._Memory(8000 * mib, 6000 * mib, 0, 0,
                                        vram_room=400 * mib, allocated=4000 * mib, reserved=4000 * mib)
        with patch.object(planner, "snapshot", side_effect=[squeezed, after_release]), \
                patch.object(planner, "release_cache") as release:
            self.assertIs(planner.before_batch(), after_release)
        release.assert_called_once()

    def test_allocation_failures_and_smaller_retry(self):
        planner = self.planner
        for message in ("HIPBLAS_STATUS_ALLOC_FAILED", "rocblas_status_memory_error", "miopenStatusAllocFailed"):
            with self.subTest(message=message):
                self.assertEqual(self.sam.memory_error_resource(RuntimeError(message)), "vram")
        self.assertEqual(self.sam.memory_error_resource(MemoryError()), "ram")
        self.assertEqual(self.sam.memory_error_resource(RuntimeError("DefaultCPUAllocator: can't allocate memory")), "ram")
        self.assertIsNone(self.sam.memory_error_resource(RuntimeError("MIOpen convolution shape mismatch")))
        with patch.object(self.sam.torch.cuda, "device", return_value=nullcontext()), \
                patch.object(self.sam.torch.cuda, "empty_cache"):
            planner.retry(5, "vram")
            self.assertEqual(planner.retry_size, 2)
            self.assertEqual(planner.retry_limit, 2)
            planner.retry(1, "vram")
            self.assertEqual(planner.retry_limit, 1)
            self.assertTrue(planner.low_memory)
        self.assertEqual(planner.info["retries"], 2)

    def test_cached_tokens_can_recover_body_points_without_hand_decoding(self):
        import numpy as np
        import torch
        from flowhmr.utils import runtime_sam_features as features, runtime_video_processing as video

        extractor = features.Sam3DTokenExtractor.__new__(features.Sam3DTokenExtractor)
        extractor.estimator = SimpleNamespace(device="cpu")
        extractor.frame_batch_size, extractor.hand_stride = 2, 1
        extractor._xpu_backbone = None
        extractor._get_total_frames = lambda _: 5
        cap = Mock()
        cap.get.return_value = 8
        cap.read.side_effect = [(True, np.full((8, 8, 3), i, np.uint8)) for i in range(5)]
        observations = []

        def extract(images, *args, **kwargs):
            self.assertTrue(kwargs["hand_boxes_only"])
            kwargs["observations_out"].extend(int(frame[0, 0, 0]) for frame in images)
            return torch.ones(len(images), 2, 4)

        extractor.extract_frames = extract
        with patch.object(video, "open_video_at_frame", return_value=cap):
            boxes = extractor.extract_video_hand_boxes("input", bbox_xyxy=torch.zeros(5, 4),
                K_all=torch.eye(3).repeat(5, 1, 1), observations_out=observations)
        self.assertEqual(boxes.shape, (5, 2, 4))
        self.assertEqual(observations, list(range(5)))
        cap.release.assert_called_once()

    def test_oom_replays_queued_frames_and_commits_outputs_once(self):
        import numpy as np
        import torch
        from flowhmr.utils import runtime_sam_features as features, runtime_video_processing as video

        extractor = features.Sam3DTokenExtractor.__new__(features.Sam3DTokenExtractor)
        extractor.estimator = SimpleNamespace(device="cuda:0")
        extractor.frame_batch_size, extractor.hand_stride = 16, 1
        extractor._xpu_backbone = None
        extractor._body_tokens, extractor._hand_tokens = [], []
        extractor._get_total_frames = lambda _: 5
        cap = Mock()
        cap.get.return_value = 8
        cap.read.side_effect = [(True, np.full((8, 8, 3), i, np.uint8)) for i in range(5)]
        planner = self.planner
        planner.before_batch = Mock(return_value=self.sam._Memory(
            0, 6000 * self.mib, 0, 0, vram_room=6000 * self.mib))
        planner.snapshot = planner.before_batch
        planner.begin = planner.release_cache = Mock()
        attempts, boxes, obs, details = [], [], [], []
        placement = SimpleNamespace(streaming=False, park_inactive=None)

        def stream(_planner):
            self.assertFalse(placement.streaming)
            placement.streaming = True
            return True

        def extract(images, *args, **kwargs):
            ids = [int(frame[0, 0, 0]) for frame in images]
            attempts.append((ids, kwargs["merge_hands"], placement.streaming))
            kwargs["hand_boxes_out"].extend(ids)
            kwargs["observations_out"].extend(ids)
            if ids[0] == 1 and not placement.streaming:
                raise torch.cuda.OutOfMemoryError("injected")
            return torch.tensor(ids).reshape(-1, 1)

        placement.stream = stream
        extractor.extract_frames = extract
        with (patch.object(video, "open_video_at_frame", return_value=cap),
              patch.object(features, "SAMBatchPlanner", return_value=planner),
              patch.object(planner.accelerator, "max_memory_allocated", return_value=0),
              patch.object(planner.accelerator, "max_memory_reserved", return_value=0)):
            output = extractor.extract_video_tokens("input", bbox_xyxy=torch.zeros(5, 4),
                K_all=torch.eye(3).repeat(5, 1, 1), hand_boxes_out=boxes, observations_out=obs,
                adaptive_batch=True, batch_cb=details.append, placement=placement)
        self.assertEqual(attempts[1:5], [([1, 2], True, False), ([1], True, False),
                                         ([1], False, False), ([1], False, True)])
        for result in (boxes, obs, output[:, 0].tolist()):
            self.assertEqual(result, list(range(5)))
        self.assertEqual(details[-1]["retries"], 3)
        self.assertTrue(details[-1]["streaming"])
        self.assertEqual(cap.read.call_count, 5)
        cap.release.assert_called_once()

    def test_sparse_interpolation_across_blocks(self):
        import numpy as np
        import torch
        from flowhmr.utils.runtime_sam_features import fill_hand_slots

        torch.set_num_threads(min(torch.get_num_threads(), 4))
        total = 640
        indices = np.array([5, 31, 237, 411, 620])
        tokens = torch.full((total, 3072), torch.nan)
        tokens[:, :1024] = 7
        tokens[indices, 1024:] = torch.from_numpy(indices.astype(np.float32))[:, None]
        ordinary = fill_hand_slots(tokens, indices)
        result = fill_hand_slots(tokens, indices, in_place=True)
        self.assertIs(result, tokens)
        self.assertTrue(torch.equal(result, ordinary))
        expected = np.interp(np.arange(total), indices, indices)
        np.testing.assert_allclose(result[:, 1024].numpy(), expected, atol=1e-4)
        self.assertTrue(torch.all(result[:, :1024] == 7))
