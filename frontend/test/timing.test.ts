import { STEP_KEYS, type Timings } from "@/lib/api";
import { describe as say, failedStep, timeBar, type Bar } from "@/lib/timing";

import { recorded, type Name } from "./results";

const times = (...ms: number[]) =>
  Object.fromEntries(STEP_KEYS.map((key, index) => [key, ms[index]])) as Timings;
const bar = (timings: Timings, failed = -1) => timeBar(timings, failed) as Bar;

describe("the time bar", () => {
  it.each<Name>(["working", "slow", "broken"])("draws every step of %s at its true size", (name) => {
    const timings = recorded(name).timings as Timings;
    const sum = STEP_KEYS.reduce((all, key) => all + timings[key], 0);
    const { parts } = bar(timings);
    STEP_KEYS.forEach((key, index) => {
      expect(parts[index].size).toBeCloseTo((timings[key] / sum) * 100, 9);
    });
    expect(parts[4].from + parts[4].size).toBeCloseTo(100, 9);
  });

  it("never enlarges a tiny step", () => {
    expect(bar(times(1, 1, 1, 99_996, 1)).parts[0].size).toBeCloseTo(0.001, 9);
  });

  it("has labels that add up to the total, whatever is rounded", () => {
    let seed = 7;
    const random = () => (seed = (seed * 16807) % 2147483647) / 2147483647;
    for (let round = 0; round < 500; round++) {
      const ms = STEP_KEYS.map(() => Math.round(random() ** 4 * 30_000 * 10) / 10);
      const { parts, total } = bar(times(...ms));
      expect(parts.reduce((sum, part) => sum + part.ms, 0)).toBe(total);
      expect(parts.every((part) => part.ms >= 0)).toBe(true);
    }
  });

  it.each([0.4, 3, 149, 265, 11_649, 120_000])("has a few round marks for %s ms", (end) => {
    const { ticks } = bar(times(end, 0, 0, 0, 0));
    expect(ticks.length).toBeGreaterThan(0);
    expect(ticks.length).toBeLessThanOrEqual(5);
    expect(new Set(ticks.map(({ ms }) => Math.round(ms))).size).toBe(ticks.length);
    for (const { ms, at } of ticks) expect(at).toBeCloseTo((ms / end) * 100, 6);
  });

  it("draws nothing when there is no time", () => {
    expect(timeBar(times(0, 0, 0, 0, 0), -1)).toBeNull();
  });

  it("says that http has no certificate step", () => {
    expect(bar(times(3, 20, 0, 60, 1)).parts[2].state).toBe("not used");
    expect(bar(times(3, 20, 0, 0, 0), 1).parts[2].state).toBe("not reached");
  });
});

describe("the step that failed", () => {
  it("is the last one that took time, when nothing was answered", () => {
    expect(failedStep(times(9, 0, 0, 0, 0), false, false)).toBe(0);
    expect(failedStep(times(9, 10_000, 0, 0, 0), false, false)).toBe(1);
    expect(failedStep(times(9, 20, 0, 9_000, 0), false, false)).toBe(3);
  });
  it("is reading, when the answer was cut off", () => {
    expect(failedStep(times(9, 20, 30, 50, 9_000), true, true)).toBe(4);
  });
  it("is none, when a whole answer came back", () => {
    expect(failedStep(times(9, 20, 30, 50, 0), true, false)).toBe(-1);
  });
  it("is unknown after a redirect, whose times are added up", () => {
    expect(failedStep(times(9, 20, 30, 50, 2), false, false)).toBe(-1);
  });
});

describe("the sentence under the bar", () => {
  it("names the longest step", () => {
    expect(say(bar(recorded("broken").timings as Timings))).toBe(
      "The longest step was waiting, at 53 ms of 149.",
    );
  });
  it("explains a bar that is nearly all one step", () => {
    expect(say(bar(recorded("slow").timings as Timings))).toContain(
      "Waiting took 11,558 of the 11,649 ms. The four other steps took 91 ms together.",
    );
  });
  it("says where a check stopped", () => {
    expect(say(bar(times(9, 1, 0, 0, 0), 1))).toBe(
      "The check stopped at connection. The steps after it never started.",
    );
  });
});
