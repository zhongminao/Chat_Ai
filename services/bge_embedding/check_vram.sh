#!/usr/bin/env bash
set -eu

gpu=${CUDA_VISIBLE_DEVICES:?Set CUDA_VISIBLE_DEVICES to a single NVIDIA GPU index or UUID}
minimum_mib=${BGE_EMBED_MIN_FREE_MIB:?Set BGE_EMBED_MIN_FREE_MIB}
free_mib=$(nvidia-smi --id="$gpu" --query-gpu=memory.free --format=csv,noheader,nounits)
if [[ ! $free_mib =~ ^[0-9]+$ || ! $minimum_mib =~ ^[1-9][0-9]*$ ]]; then
    printf 'BGE-M3 could not check GPU %s free VRAM: %s MiB (required %s MiB)\n' "$gpu" "$free_mib" "$minimum_mib" >&2
    exit 1
fi
if (( free_mib < minimum_mib )); then
    printf 'BGE-M3 skipped startup: GPU %s has %s MiB free, requires %s MiB\n' "$gpu" "$free_mib" "$minimum_mib" >&2
    exit 1
fi
printf 'BGE-M3 GPU %s VRAM check passed: %s MiB free, requires %s MiB\n' "$gpu" "$free_mib" "$minimum_mib"
