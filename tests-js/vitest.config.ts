import { defineConfig } from 'vitest/config'

import { workerSlotLimit } from '../scripts/vitest-worker-slots.mjs'

export default defineConfig(async () => ({
  test: {
    maxWorkers: process.env.GITHUB_ACTIONS ? 2 : await workerSlotLimit(),
    environment: 'node',
    include: ['**/*.test.ts', '**/*.test.mjs'],
  },
}))
