import fs from 'node:fs';
import path from 'node:path';
import type { ModelLimitSource } from '../shared/types.js';
import builtinModels from './models.json' with { type: 'json' };

export interface ModelLimitLookup {
  limitTokens: number;
  limitSource: ModelLimitSource;
}

interface BuiltinModelConfig {
  defaultLimit: number;
  exact: Record<string, number>;
  patterns: Array<{ pattern: string; limit: number }>;
}

const config = builtinModels as BuiltinModelConfig;
const compiledPatterns = config.patterns.map((entry) => ({
  regex: new RegExp(entry.pattern, 'i'),
  limit: entry.limit,
}));

const EFFORT_AND_ROUTING_SUFFIXES = new Set([
  'xhigh',
  'high',
  'medium',
  'low',
  'minimal',
  'thinking',
  'reasoning',
  'tiered',
  'default',
  'standard',
]);

export function normalizeModelKey(model: string): string {
  return model.trim().toLowerCase();
}

export function formatModelDisplayName(model: string): string {
  let trimmed = (model || '').trim();
  if (!trimmed || trimmed.toLowerCase() === 'unknown') return 'Unknown Model';

  const parenMatch = trimmed.match(/\s*\(([^()]+)\)\s*$/);
  if (parenMatch) {
    const candidateTag = parenMatch[1]!.trim().toLowerCase();
    if (EFFORT_AND_ROUTING_SUFFIXES.has(candidateTag)) {
      trimmed = trimmed.slice(0, parenMatch.index).trim();
    }
  }

  // Strip trailing YYYYMMDD date suffix if present
  const withoutDate = trimmed.replace(/-\d{8}$/, '');
  const parts = withoutDate.split(/[\s_-]+/).filter(Boolean);
  if (parts.length === 0) return (model || '').trim();

  while (parts.length > 2 && EFFORT_AND_ROUTING_SUFFIXES.has(parts[parts.length - 1]!.toLowerCase())) {
    parts.pop();
  }

  const formattedParts = parts.map((part) => {
    const lower = part.toLowerCase();
    if (/^\d+(\.\d+)?$/.test(part)) return part;
    if (lower === 'gpt') return 'GPT';
    if (lower === 'o3' || lower === 'o4' || lower === 'o1') return lower;
    return part.charAt(0).toUpperCase() + part.slice(1);
  });

  return formattedParts.join(' ');
}

function modelSlugRank(model: string): [number, number, number] {
  const trimmed = (model || '').trim();
  const isSlug = Boolean(trimmed) && trimmed.toLowerCase() !== 'unknown' && !/\s/.test(trimmed);
  const tokens = trimmed.toLowerCase().split(/[\s_-]+/).filter(Boolean);
  const noRouting =
    isSlug && !tokens.some((tok) => tok === 'tiered' || tok === 'default' || tok === 'standard');
  const noEffort = isSlug && !tokens.some((tok) => EFFORT_AND_ROUTING_SUFFIXES.has(tok));
  return [isSlug ? 1 : 0, noRouting ? 1 : 0, noEffort ? 1 : 0];
}

export function isPreferredModelSlug(candidate: string, current: string): boolean {
  const [c0, c1, c2] = modelSlugRank(candidate);
  const [r0, r1, r2] = modelSlugRank(current);
  return c0 > r0 || (c0 === r0 && (c1 > r1 || (c1 === r1 && c2 > r2)));
}

export function loadUserModelLimits(pluginDataDir: string): Record<string, number> {
  const filePath = path.join(pluginDataDir, 'user-models.json');
  try {
    if (!fs.existsSync(filePath)) return {};
    const raw = fs.readFileSync(filePath, 'utf8');
    const parsed = JSON.parse(raw) as unknown;
    if (!parsed || typeof parsed !== 'object' || Array.isArray(parsed)) return {};

    const result: Record<string, number> = {};
    for (const [key, value] of Object.entries(parsed as Record<string, unknown>)) {
      if (typeof value === 'number' && Number.isFinite(value) && value > 0) {
        result[normalizeModelKey(key)] = Math.round(value);
      }
    }
    return result;
  } catch {
    return {};
  }
}

export function saveUserModelLimit(
  pluginDataDir: string,
  model: string,
  limitTokens: number,
): Record<string, number> {
  const key = normalizeModelKey(model);
  if (!key) {
    throw new Error('Model name must not be empty');
  }
  if (!Number.isFinite(limitTokens) || limitTokens < 1000 || limitTokens > 100_000_000) {
    throw new Error('limitTokens must be between 1000 and 100000000');
  }

  const current = loadUserModelLimits(pluginDataDir);
  current[key] = Math.round(limitTokens);

  fs.mkdirSync(pluginDataDir, { recursive: true });
  const filePath = path.join(pluginDataDir, 'user-models.json');
  const tmpPath = path.join(
    pluginDataDir,
    `.user-models.${process.pid}.${Date.now()}.tmp`,
  );
  fs.writeFileSync(tmpPath, JSON.stringify(current, null, 2) + '\n', 'utf8');
  fs.renameSync(tmpPath, filePath);
  return current;
}

export function deleteUserModelLimit(
  pluginDataDir: string,
  model: string,
): Record<string, number> {
  const key = normalizeModelKey(model);
  const current = loadUserModelLimits(pluginDataDir);
  if (!key || !(key in current)) {
    return current;
  }
  delete current[key];

  const filePath = path.join(pluginDataDir, 'user-models.json');
  try {
    fs.mkdirSync(pluginDataDir, { recursive: true });
    const tmpPath = path.join(
      pluginDataDir,
      `.user-models.${process.pid}.${Date.now()}.tmp`,
    );
    fs.writeFileSync(tmpPath, JSON.stringify(current, null, 2) + '\n', 'utf8');
    fs.renameSync(tmpPath, filePath);
  } catch {
    // ignore write failure if dir cannot be created
  }
  return current;
}

export function resolveModelLimit(
  model: string,
  userLimits: Record<string, number> = {},
  nativeLimitTokens?: number,
): ModelLimitLookup {
  const key = normalizeModelKey(model);
  if (!key) {
    if (
      typeof nativeLimitTokens === 'number' &&
      Number.isFinite(nativeLimitTokens) &&
      nativeLimitTokens > 0
    ) {
      return {
        limitTokens: Math.round(nativeLimitTokens),
        limitSource: 'native',
      };
    }
    return { limitTokens: config.defaultLimit, limitSource: 'default' };
  }

  const custom = userLimits[key];
  if (typeof custom === 'number' && custom > 0) {
    return { limitTokens: custom, limitSource: 'custom' };
  }

  if (
    typeof nativeLimitTokens === 'number' &&
    Number.isFinite(nativeLimitTokens) &&
    nativeLimitTokens > 0
  ) {
    return {
      limitTokens: Math.round(nativeLimitTokens),
      limitSource: 'native',
    };
  }

  const exact = config.exact[key];
  if (typeof exact === 'number' && exact > 0) {
    return { limitTokens: exact, limitSource: 'builtin' };
  }

  for (const { regex, limit } of compiledPatterns) {
    if (regex.test(key)) {
      return { limitTokens: limit, limitSource: 'builtin' };
    }
  }

  return { limitTokens: config.defaultLimit, limitSource: 'default' };
}
