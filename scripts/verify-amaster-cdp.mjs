#!/usr/bin/env node

import { chromium } from "playwright-core";

const targets = [
  {
    lane: "A",
    port: 9226,
    profile: "session-a-cdb",
    expectedPath: "/CDB",
    expectedHost: "120.48.95.161:3100",
  },
  {
    lane: "C",
    port: 9229,
    profile: "session-c-cdc",
    expectedPath: "/CDC",
    expectedHost: "120.48.95.161:3100",
  },
  {
    lane: "B",
    port: 9231,
    profile: "session-b-local",
    expectedPath: "/B",
    expectedHost: "127.0.0.1:3101",
  },
];

const timeoutMs = 5000;
const requestedLanes = parseRequestedLanes();

function parseRequestedLanes() {
  const lanesArg = process.argv.find((arg) => arg.startsWith("--lanes="));
  const raw = lanesArg ? lanesArg.slice("--lanes=".length) : process.env.AMASTER_CDP_LANES;
  if (!raw) {
    return null;
  }
  return new Set(
    raw
      .split(",")
      .map((lane) => lane.trim().toUpperCase())
      .filter(Boolean),
  );
}

function pageSummary(page) {
  return {
    url: page.url(),
    title: "",
  };
}

function matchesTarget(url, target) {
  try {
    const parsed = new URL(url);
    return parsed.host === target.expectedHost && parsed.pathname.startsWith(target.expectedPath);
  } catch {
    return false;
  }
}

async function inspectTarget(target) {
  const endpoint = `http://127.0.0.1:${target.port}`;
  const browser = await chromium.connectOverCDP(endpoint, {
    timeout: timeoutMs,
    noDefaults: true,
  });
  try {
    const contexts = browser.contexts();
    const pages = contexts.flatMap((context) => context.pages());
    const summaries = [];
    for (const page of pages) {
      const summary = pageSummary(page);
      try {
        summary.title = await page.title({ timeout: 1000 });
      } catch {
        summary.title = "";
      }
      summaries.push(summary);
    }
    return {
      lane: target.lane,
      port: target.port,
      profile: target.profile,
      endpoint,
      ok: summaries.some((page) => matchesTarget(page.url, target)),
      pages: summaries,
    };
  } finally {
    await browser.close();
  }
}

const results = [];
for (const target of targets.filter((item) => !requestedLanes || requestedLanes.has(item.lane))) {
  try {
    results.push(await inspectTarget(target));
  } catch (error) {
    results.push({
      lane: target.lane,
      port: target.port,
      profile: target.profile,
      endpoint: `http://127.0.0.1:${target.port}`,
      ok: false,
      error: error instanceof Error ? error.message : String(error),
      pages: [],
    });
  }
}

console.log(JSON.stringify({ ts: new Date().toISOString(), results }, null, 2));
process.exitCode = results.every((result) => result.ok) ? 0 : 1;
