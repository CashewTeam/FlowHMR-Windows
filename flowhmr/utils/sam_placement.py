"""Bound SAM's resident weights on dedicated GPUs, including mid-job downgrades."""

from contextlib import closing
from itertools import chain

import torch

from .sam_batch import MIB, SAMBatchPlanner, SAMMemoryError, memory_error_resource, require_inference_ram


def module_bytes(module):
    return sum(t.numel() * t.element_size() for t in chain(module.parameters(), module.buffers()))


class _StreamedBlock(torch.nn.Module):
    """Keep the original block on the host, transferring a single layer per call."""

    def __init__(self, block):
        super().__init__()
        self.block = block

    def _apply(self, fn, recurse=True):
        # Exclude these weights from the engine's model.to(device) transfer.
        return self

    def forward(self, x, *args, **kwargs):
        tensors = chain(self.block.named_parameters(), self.block.named_buffers())
        state = {name: t.to(x.device, non_blocking=True) for name, t in tensors}
        return torch.func.functional_call(self.block, state, (x, *args), kwargs, strict=True)


class SAMPlacement:
    """Scoped to one automatic SAM stage. The engine parks the model afterwards."""

    def __init__(self, model, device, *, park_inactive=None):
        self.model = model
        self.device = device
        self.park_inactive = park_inactive
        self.repacked = False
        self.encoder = getattr(getattr(model, "backbone", None), "encoder", None)
        self.original = None

    @property
    def streaming(self):
        return self.original is not None

    def _can_stream(self, planner):
        blocks = getattr(self.encoder, "blocks", None)
        return (not self.streaming and not planner.shared_gpu and
                isinstance(blocks, torch.nn.ModuleList) and len(blocks) > 0)

    def restore(self):
        if self.streaming:
            self.encoder.blocks = self.original
            self.original = None

    def stream(self, planner):
        if not self._can_stream(planner):
            return False
        blocks = self.encoder.blocks
        # During a mid-job downgrade the blocks are already on the GPU.
        # Check RAM before moving them, and leave the stage parked on failure.
        if any(t.device.type != "cpu" for t in blocks.parameters()):
            require_inference_ram(module_bytes(blocks) + 256 * MIB)
            blocks.to("cpu")
        self.original = blocks
        self.encoder.blocks = torch.nn.ModuleList(_StreamedBlock(block) for block in blocks)
        planner.release_cache()
        print("  [sam] Low VRAM: streaming encoder layers from RAM, keeping GPU inference", flush=True)
        return True

    def _move_streamed(self, planner, layer):
        try:
            self.model.to(self.device)
        except (MemoryError, RuntimeError, OSError) as error:
            if memory_error_resource(error) == "vram":
                raise SAMMemoryError("vram") from error
            raise
        if planner.before_batch().vram_room < layer + 256 * MIB:
            raise SAMMemoryError("vram")

    def repack(self, planner):
        """Release partially occupied CUDA segments once after a mid-stage downgrade."""
        if not self.streaming or self.repacked or planner.shared_gpu:
            return False
        self.repacked = True
        memory = planner.before_batch()
        layer = max(map(module_bytes, self.original))
        if memory.fragmented < 64 * MIB or memory.vram_room + memory.fragmented < 256 * MIB + layer:
            return False
        require_inference_ram(module_bytes(self.model) - module_bytes(self.original) + 256 * MIB)
        self.model.to("cpu")
        planner.release_cache()
        self._move_streamed(planner, layer)
        print("  [sam] Repacked streamed model to release fragmented VRAM", flush=True)
        return True

    def load(self):
        with closing(SAMBatchPlanner(self.device, 0)) as planner:
            if not self._can_stream(planner):
                self.model.to(self.device)
                return

            # A one-frame plan must fit *after* moving weights. Leave space for
            # allocator rounding, the first forward, and a transient block.
            weights = module_bytes(self.model)
            if planner.before_batch().vram_room >= weights + 512 * MIB:
                try:
                    self.model.to(self.device)
                    return
                except (MemoryError, RuntimeError, OSError) as error:
                    if memory_error_resource(error) != "vram":
                        raise
                # A concurrent allocation can invalidate preflight halfway
                # through module.to(). Unwind that exception before retrying.
                self.model.to("cpu")
                planner.release_cache()
            blocks = self.encoder.blocks
            # Leave room for one crop and a layer. Check actual allocator
            # rounding after transfer, rather than charging a second fixed pad.
            layer = max(map(module_bytes, blocks))
            minimum = weights - module_bytes(blocks) + layer + 256 * MIB
            if planner.before_batch().vram_room < minimum:
                raise SAMMemoryError("vram")
            self.stream(planner)
            self._move_streamed(planner, layer)
