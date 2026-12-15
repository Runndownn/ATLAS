"""Minimal public-SDK analyzer example.

The host supplies ``AnalysisContext``. The analyzer does not open paths,
import persistence/runtime modules, or mutate lifecycle state.
"""

from atlas.plugin_sdk import (
    AnalysisContext,
    AnalysisFinding,
    Analyzer,
    EvidenceType,
    FindingConfidence,
    FindingSeverity,
    PluginDescriptor,
    PluginProvenance,
    PluginResourceLimits,
)


DESCRIPTOR = PluginDescriptor(
    plugin_id="example.minimal",
    plugin_version="1.0.0",
    api_min_version="1.0",
    api_max_version="1.0",
    input_content_types=("text/plain",),
    input_artifact_types=("file",),
    output_schema_versions=("1.0",),
    resources=PluginResourceLimits(
        max_cpu_seconds=5,
        max_memory_bytes=16 * 1024 * 1024,
        max_temp_bytes=1024 * 1024,
        max_processes=0,
        timeout_seconds=30,
    ),
    provenance=PluginProvenance(
        publisher="ATLAS SDK example",
        source_ref="synthetic://atlas-plugin-sdk/example",
        build_digest="a" * 64,
    ),
    supported_backends=("in_process", "isolated_process"),
    deterministic=True,
    cacheable=True,
)


class MinimalAnalyzer:
    """Read a bounded mediated input and return one untrusted finding."""

    descriptor = DESCRIPTOR

    async def analyze(self, context: AnalysisContext) -> tuple[AnalysisFinding, ...]:
        limit = max(1, min(context.input.size_bytes or 1, 4096))
        data = await context.read_input(max_bytes=limit)
        return (
            AnalysisFinding(
                plugin_id=self.descriptor.plugin_id,
                plugin_version=self.descriptor.plugin_version,
                output_schema_version="1.0",
                category="example.input_observed",
                observation=f"synthetic input bytes observed: {len(data)}",
                source_ref=context.input.source_ref,
                content_ref=context.input.content_ref,
                severity=FindingSeverity.INFO,
                confidence=FindingConfidence.HIGH,
                evidence_type=EvidenceType.DIRECT_OBSERVATION,
            ),
        )


plugin: Analyzer = MinimalAnalyzer()


__all__ = ["DESCRIPTOR", "MinimalAnalyzer", "plugin"]
