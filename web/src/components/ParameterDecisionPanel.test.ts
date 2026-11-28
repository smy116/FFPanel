import { mount } from '@vue/test-utils'
import { describe, expect, it } from 'vitest'
import ParameterDecisionPanel from './ParameterDecisionPanel.vue'
import type { ParameterDecision } from '../types'

describe('ParameterDecisionPanel', () => {
  it('shows configured advanced parameters and hides default ones under changedOnly', () => {
    const decision: ParameterDecision = {
      source: { video: { codec: 'h264', width: 1920, height: 1080, bitrateKbps: 4000 } },
      requested: {
        hardwareMode: 'cpu_cpu',
        rateControl: 'vbr',
        gopSize: 60,
        preset: 'quality',
        faststart: true,
        audioBitrateKbps: 192,
        extraFfmpegArgs: '-bf 2',
      },
      effective: {
        hardwareMode: 'cpu_cpu',
        rateControl: 'vbr',
        gopSize: 60,
        preset: 'slow',
        faststart: true,
        audioBitrateKbps: 192,
        extraFfmpegArgs: ['-bf', '2'],
      },
      reasons: [],
      ffmpegArgv: ['ffmpeg', '-g', '60', '-preset', 'slow', '-movflags', '+faststart', '-bf', '2'],
    }
    const wrapper = mount(ParameterDecisionPanel, { props: { decision } })
    const text = wrapper.text()
    expect(text).toContain('gopSize')
    expect(text).toContain('60')
    expect(text).toContain('preset')
    expect(text).toContain('画质优先')
    expect(text).toContain('slow')
    expect(text).toContain('faststart')
    expect(text).toContain('开启')
    expect(text).toContain('audioBitrateKbps')
    expect(text).toContain('192')
    expect(text).toContain('extraFfmpegArgs')
    expect(text).toContain('-bf 2')
  })

  it('keeps untouched default advanced parameters hidden when changedOnly is enabled', () => {
    const decision: ParameterDecision = {
      source: { video: { codec: 'h264', width: 1280, height: 720, bitrateKbps: 2000 } },
      requested: {
        hardwareMode: 'cpu_cpu',
        rateControl: 'vbr',
        gopSize: null,
        preset: 'auto',
        faststart: false,
        audioBitrateKbps: null,
        extraFfmpegArgs: null,
      },
      effective: {
        hardwareMode: 'cpu_cpu',
        rateControl: 'vbr',
      },
      reasons: [],
      ffmpegArgv: ['ffmpeg'],
    }
    const wrapper = mount(ParameterDecisionPanel, { props: { decision } })
    const text = wrapper.text()
    expect(text).toContain('rateControl')
    expect(text).not.toContain('gopSize')
    expect(text).not.toContain('preset')
    expect(text).not.toContain('faststart')
    expect(text).not.toContain('audioBitrateKbps')
    expect(text).not.toContain('extraFfmpegArgs')
  })
})
