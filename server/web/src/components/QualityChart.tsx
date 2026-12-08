import { Chart } from "@cloudflare/kumo/components/chart";
import { Popover } from "@cloudflare/kumo/components/popover";
import { RocketLaunchIcon } from "@phosphor-icons/react/dist/icons/RocketLaunch";
import { BarChart, LineChart } from "echarts/charts";
import { AriaComponent, GridComponent, LegendComponent, MarkLineComponent, TooltipComponent } from "echarts/components";
import * as echarts from "echarts/core";
import { CanvasRenderer } from "echarts/renderers";
import { useEffect, useMemo, useRef, useState, type ReactNode } from "react";
import type { ChartMark, ChartTheme } from "../lib/chart-options.ts";
import { useTheme } from "../lib/theme.ts";
import { ReleasePopup } from "./ReleaseTag.tsx";

// MARK: - ECharts host

echarts.use([AriaComponent, BarChart, CanvasRenderer, GridComponent, LegendComponent, LineChart, MarkLineComponent, TooltipComponent]);

function readTheme(mode: "light" | "dark"): ChartTheme {
  const css = getComputedStyle(document.documentElement);
  const token = (name: string) => css.getPropertyValue(name).trim();
  return {
    mode,
    text: token("--text"),
    muted: token("--text-muted"),
    grid: token("--chart-grid"),
    axis: token("--chart-axis"),
    surface: token("--surface"),
    border: token("--border"),
    danger: token("--danger"),
    over: token("--over"),
  };
}

/**
 * Chart colors from the current theme's tokens. Read in a passive effect,
 * which runs after the theme provider has switched the root attribute.
 */
function useChartTheme(): ChartTheme {
  const { theme } = useTheme();
  const [chartTheme, setChartTheme] = useState(() => readTheme(theme));
  useEffect(() => setChartTheme(readTheme(theme)), [theme]);
  return chartTheme;
}

interface Placed {
  mark: ChartMark;
  left: number;
  top: number;
  height: number;
}

/**
 * `describe` says what the chart shows; its numbers are in the table beside
 * it. Each mark is a line with a rocket on top, and the whole line is a button
 * that opens what was released: a canvas line cannot be tapped or focused.
 */
export function QualityChart({ build, height, describe, marks = NO_MARKS }: {
  build: (theme: ChartTheme) => object;
  height: number;
  describe: string;
  marks?: readonly ChartMark[];
}) {
  const theme = useChartTheme();
  const options = useMemo(() => build(theme), [build, theme]);
  const chart = useRef<echarts.ECharts | null>(null);
  const [placed, setPlaced] = useState<Placed[]>([]);

  useEffect(() => {
    const instance = chart.current;
    if (!instance || marks.length === 0) {
      setPlaced([]);
      return;
    }
    // The plot's place is known only once it is drawn, and changes with its width.
    const place = () => {
      if (instance.isDisposed()) return;
      const { min, max } = axisEnds(instance);
      const top = instance.convertToPixel({ yAxisIndex: 0 }, max) - ROCKET;
      const bottom = instance.convertToPixel({ yAxisIndex: 0 }, min);
      const next = marks.map((mark) => ({ mark, left: instance.convertToPixel({ xAxisIndex: 0 }, mark.x), top, height: bottom - top }));
      setPlaced((now) => (JSON.stringify(now.map(position)) === JSON.stringify(next.map(position)) ? now : next));
    };
    instance.on("finished", place);
    place();
    return () => {
      if (!instance.isDisposed()) instance.off("finished", place);
    };
  }, [marks, options, theme.mode]);

  return (
    <div className="chart-box">
      <div role="img" aria-label={describe}>
        <Chart
          ref={chart as never}
          echarts={echarts}
          options={{ ...options, aria: { enabled: true, description: describe } } as never}
          optionUpdateBehavior={{ notMerge: true }}
          height={height}
          isDarkMode={theme.mode === "dark"}
        />
      </div>
      {placed.map(({ mark, left, top, height: tall }) => (
        <Popover key={mark.x}>
          <Popover.Trigger
            openOnHover
            delay={80}
            render={
              <button type="button" className="line-mark" style={{ left, top, height: tall }} aria-label={`${mark.title}: ${mark.items.map((item) => item.title).join("; ")}`}>
                <RocketLaunchIcon size={12} weight="fill" aria-hidden />
              </button>
            }
          />
          <ReleasePopup title={mark.title} items={mark.items} />
        </Popover>
      ))}
    </div>
  );
}

const NO_MARKS: readonly ChartMark[] = [];
/** The rocket's height over the plot. */
const ROCKET = 28;
const position = ({ mark, left, height }: Placed) => [mark.x, Math.round(left), Math.round(height)];

/** The values at the bottom and the top of the plot; every chart here sets both. */
function axisEnds(instance: echarts.ECharts): { min: number; max: number } {
  const axis = (instance.getOption()["yAxis"] as { min?: number; max?: number }[])[0];
  return { min: axis?.min ?? 0, max: axis?.max ?? 0 };
}

/** Names the dashed line of a chart. */
export function LimitKey({ children }: { children: ReactNode }) {
  return <span className="limit-key"><i aria-hidden />{children}</span>;
}
