import { shallowRef } from 'vue'
import { flushPromises, mount } from '@vue/test-utils'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { CompanionFile, TaskFile } from '../types'
import FileTable from './FileTable.vue'

const measureElement = vi.hoisted(() => vi.fn())

vi.mock('@tanstack/vue-virtual', () => ({
  useVirtualizer: () => shallowRef({
    getTotalSize: () => 94,
    getVirtualItems: () => [
      { index: 0, key: 'file-1', start: 0, size: 47, end: 47, lane: 0 },
      { index: 1, key: 'companion-1', start: 47, size: 47, end: 94, lane: 0 },
    ],
    measureElement,
  }),
}))

const video: TaskFile = {
  id: 'file-1', taskId: 'task-1', relativePath: 'movie.mp4', stage: 'completed', attempt: 1,
  sourceSize: 1024, finalOutputPath: null, artifactSize: 512, progress: null,
  parameterDecision: { source: { bitrateKbps: 228 }, requested: { bitrateKbps: 2000, rateControl: 'vbr' }, effective: { bitrateKbps: 228, rateControl: 'vbr' }, reasons: [], ffmpegArgv: ['ffmpeg', '-i', 'movie.mp4'] },
  ffmpegOutput: 'frame=120 fps=30.0 bitrate=1800k',
  lastError: null, lastExitCode: 0, version: 1, startedAt: null, finishedAt: null, updatedAt: '',
}

const companion: CompanionFile = {
  id: 'companion-1', taskId: 'task-1', relativePath: 'cover.jpg', category: 'other', stage: 'completed',
  attempt: 1, sourceSize: 2048, finalOutputPath: null, lastError: null, version: 1, updatedAt: '',
}

describe('file table details', () => {
  beforeEach(() => measureElement.mockClear())

  it('keeps the headers visible and opens file details in a modal', async () => {
    const wrapper = mount(FileTable, { props: { files: [video], companions: [companion] } })
    await flushPromises()

    expect(wrapper.find('.file-table-head').text()).toContain('文件类型状态尝试')
    expect(measureElement).toHaveBeenCalledTimes(2)

    await wrapper.find('.file-row').trigger('click')
    expect(document.body.textContent).toContain('文件详情')
    expect(document.body.textContent).toContain('源参数 Source')
    expect(document.body.textContent).toContain('实际参数 Effective')
    expect(document.body.textContent).toContain('rateControl')
    expect(document.body.textContent).toContain('vbr')
    expect(document.body.textContent).toContain('FFmpeg 参数')
    expect(document.body.textContent).toContain('ffmpeg -i movie.mp4')
    expect(document.body.textContent).toContain('FFmpeg 输出')
    expect(document.body.textContent).toContain('frame=120 fps=30.0 bitrate=1800k')
    expect(document.querySelector('.argv details')).toBeNull()
    expect(document.querySelector('.file-detail-scroll .dialog-heading')).toBeNull()
    expect(document.querySelector('.file-detail-scroll .file-detail-meta')).not.toBeNull()
    expect(document.querySelector('.file-detail-scroll .file-detail-path')).not.toBeNull()
    expect(document.querySelector('[id^="reka-dialog-description"]')).toBeNull()
    wrapper.unmount()
  })

  it('maps nested backend source.video fields into Source column without bogus diff rows', async () => {
    const nestedVideo: TaskFile = {
      ...video,
      parameterDecision: {
        source: {
          durationMs: 60_000,
          formatBitrateKbps: 1400,
          video: { codec: 'h264', width: 1280, height: 720, displayWidth: 1280, displayHeight: 720, bitrateKbps: 1400, fps: 30 },
          audio: [{ codec: 'aac' }],
          subtitles: [],
        },
        requested: {
          hardwareMode: 'mpp_mpp', autoFallback: true, videoCodec: 'hevc', container: 'mp4',
          height: 1080, bitrateKbps: 2000, smartBitrateCap: true, frameRate: 'source',
          rateControl: 'vbr', audioStrategy: 'copy', subtitleStrategy: 'auto',
        },
        effective: {
          hardwareMode: 'mpp_mpp', videoCodec: 'hevc', encoder: 'hevc_rkmpp', container: 'mp4',
          width: 1280, height: 720, scaleRequired: false, transformRequired: false,
          rotation: 0, normalizeSar: false, scaleFilter: null, bitrateKbps: 1400,
          frameRate: 'source', rateControl: 'vbr', audioCodec: 'copy', subtitleCodec: null,
        },
        reasons: [
          { field: 'height', code: 'resolution_not_upscaled', message: '源视频仅 720p，保持原分辨率' },
          { field: 'bitrateKbps', code: 'smart_bitrate_cap', message: '源码率 1400 kbps 低于用户上限' },
        ],
        ffmpegArgv: ['ffmpeg', '-i', 'movie.mp4'],
      },
    }
    const wrapper = mount(FileTable, { props: { files: [nestedVideo], companions: [companion] } })
    await flushPromises()
    await wrapper.find('.file-row').trigger('click')

    const rows = Array.from(document.querySelectorAll('.decision-row')).map((row) =>
      Array.from(row.children).map((cell) => cell.textContent?.trim()),
    )
    expect(rows).toContainEqual(['height', '720', '1080', '720'])
    expect(rows).toContainEqual(['bitrateKbps', '1400', '2000', '1400'])
    expect(rows.some((row) => row[0] === 'autoFallback')).toBe(false)
    expect(rows.some((row) => row[0] === 'smartBitrateCap')).toBe(false)
    expect(rows.some((row) => row[0] === 'audioStrategy')).toBe(false)
    wrapper.unmount()
  })
})
