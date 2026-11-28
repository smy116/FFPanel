<script setup lang="ts">
import { computed, ref } from "vue";
import type { ParameterDecision } from "../types";
import { modeLabel } from "../hardware";

interface DecisionRow {
  key: string;
  source: string;
  requested: string;
  effective: string;
  changed: boolean;
  alwaysVisible?: boolean;
}

const props = defineProps<{ decision: ParameterDecision }>();
const changedOnly = ref(true);
const hasFallback = computed(() =>
  props.decision.reasons.some(
    (reason) => reason.code === "transcode_auto_fallback",
  ),
);

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function hasField(record: Record<string, unknown> | null, key: string): boolean {
  return record != null && Object.prototype.hasOwnProperty.call(record, key);
}

function codecList(items: unknown): string | null {
  if (!Array.isArray(items) || !items.length) return null;
  const codecs = items
    .map((item) => (isRecord(item) && typeof item.codec === "string" ? item.codec : null))
    .filter((codec): codec is string => Boolean(codec));
  return codecs.length ? codecs.join(", ") : null;
}

function formatValue(key: string, item: unknown): string {
  if (key === "hardwareMode" && typeof item === "string") return modeLabel(item);
  if (
    (key === "autoFallback" || key === "smartBitrateCap" || key === "faststart") &&
    typeof item === "boolean"
  ) {
    return item ? "开启" : "关闭";
  }
  if (key === "preset" && typeof item === "string") {
    return (
      { auto: "自动", fast: "速度优先", balanced: "均衡", quality: "画质优先" }[item] ?? item
    );
  }
  if (key === "extraFfmpegArgs" && Array.isArray(item)) {
    return item.join(" ");
  }
  return item == null
    ? "—"
    : typeof item === "object"
      ? JSON.stringify(item)
      : String(item);
}

const rows = computed<DecisionRow[]>(() => {
  const source = props.decision.source;
  const requested = props.decision.requested;
  const effective = props.decision.effective;
  const video = isRecord(source?.video) ? source.video : null;
  const reasonFields = new Set(props.decision.reasons.map((reason) => reason.field));

  const resolvedSource: Record<string, unknown> = {
    videoCodec: video?.codec ?? source?.videoCodec,
    width: video?.displayWidth ?? video?.width ?? source?.width,
    height: video?.displayHeight ?? video?.height ?? source?.height,
    bitrateKbps: video?.bitrateKbps ?? source?.formatBitrateKbps ?? source?.bitrateKbps,
    frameRate: video?.fps ?? source?.frameRate,
    pixelFormat: video?.pixelFormat ?? source?.pixelFormat,
    rotation: video?.rotation ?? source?.rotation,
    audioStrategy: codecList(source?.audio) ?? source?.audioStrategy,
    subtitleStrategy: codecList(source?.subtitles) ?? source?.subtitleStrategy,
    rateControl: source?.rateControl,
    container: source?.container,
  };

  const effectiveAudio = hasField(effective, "audioCodec")
    ? effective?.audioCodec ?? "drop"
    : effective?.audioStrategy;
  const effectiveSubtitle = hasField(effective, "subtitleCodec")
    ? effective?.subtitleCodec ?? "drop"
    : effective?.subtitleStrategy;

  const knownKeys = [
    "hardwareMode",
    "videoCodec",
    "encoder",
    "container",
    "width",
    "height",
    "bitrateKbps",
    "frameRate",
    "rateControl",
    "gopSize",
    "preset",
    "faststart",
    "audioStrategy",
    "audioBitrateKbps",
    "subtitleStrategy",
    "extraFfmpegArgs",
    "scaleFilter",
    "hardwareDevice",
    "pixelFormat",
    "rotation",
  ] as const;

  const result: DecisionRow[] = [];
  for (const key of knownKeys) {
    const srcVal = resolvedSource[key];
    const reqVal = requested?.[key];
    const effVal =
      key === "audioStrategy"
        ? effectiveAudio
        : key === "subtitleStrategy"
          ? effectiveSubtitle
          : effective?.[key];
    if (srcVal == null && reqVal == null && effVal == null) continue;

    let changed = reasonFields.has(key);
    if (!changed && reqVal != null && effVal != null) {
      if (key === "subtitleStrategy" && reqVal === "auto") {
        changed = reasonFields.has("subtitleStrategy");
      } else if (key === "extraFfmpegArgs") {
        const normalizedReq = typeof reqVal === "string" ? reqVal.trim() : JSON.stringify(reqVal);
        const normalizedEff = Array.isArray(effVal) ? effVal.join(" ") : String(effVal);
        changed = normalizedReq !== normalizedEff;
      } else {
        changed = JSON.stringify(reqVal) !== JSON.stringify(effVal);
      }
    }
    const alwaysVisible =
      key === "rateControl" ||
      (key === "gopSize" && (reqVal != null || effVal != null)) ||
      (key === "preset" && ((reqVal != null && reqVal !== "auto") || effVal != null)) ||
      (key === "faststart" && (reqVal === true || effVal === true)) ||
      (key === "audioBitrateKbps" && (reqVal != null || effVal != null)) ||
      (key === "extraFfmpegArgs" &&
        ((typeof reqVal === "string" && reqVal.trim().length > 0) ||
          (Array.isArray(effVal) && effVal.length > 0)));
    result.push({
      key,
      source: formatValue(key, srcVal),
      requested: formatValue(key, reqVal),
      effective: formatValue(key, effVal),
      changed,
      alwaysVisible,
    });
  }

  return result.filter((row) => !changedOnly.value || row.changed || row.alwaysVisible);
});
</script>

<template>
  <div class="decision-panel">
    <div class="decision-toolbar">
      <b>{{ hasFallback ? "参数决策 · 已自动退回" : "参数决策" }}</b
      ><label><input v-model="changedOnly" type="checkbox" />只看变化项</label>
    </div>
    <div class="decision-table">
      <div class="decision-head">
        <span>字段</span><span>源参数 Source</span
        ><span>用户参数 Requested</span><span>实际参数 Effective</span>
      </div>
      <div v-for="row in rows" :key="row.key" class="decision-row">
        <b>{{ row.key }}</b
        ><span>{{ row.source }}</span
        ><span>{{ row.requested }}</span
        ><span class="effective">{{ row.effective }}</span>
      </div>
      <p v-if="!rows.length" class="muted-copy">没有自动调整的参数。</p>
    </div>
    <div v-if="decision.reasons.length" class="reason-list">
      <span
        v-for="(reason, index) in decision.reasons"
        :key="reason.code + reason.field + index"
        >{{ reason.message }}</span
      >
    </div>
    <div v-if="decision.ffmpegArgv?.length" class="argv">
      <b class="argv-heading">FFmpeg 参数</b
      ><code>{{ decision.ffmpegArgv.join(" ") }}</code>
    </div>
  </div>
</template>
