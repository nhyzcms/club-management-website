import type { ReactNode } from "react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor, within } from "@testing-library/react";

import { api } from "../api/client";
import { songApi, type SongConfig, type SongSeasonSummary } from "../api/song";

vi.mock("../components/AppShell", () => ({
  default: ({ children }: { children: ReactNode }) => <div>{children}</div>,
}));

vi.mock("../api/client", () => ({
  api: { me: vi.fn() },
}));

import SongManagePage from "../pages/song/SongManagePage";

const seasonSummary: SongSeasonSummary = {
  id: 1,
  name: "2026-2027 第一学期",
  start_date: "2026-09-01",
  end_date: "2027-01-20",
  run_weekdays: [1, 2, 3, 4, 5],
  status: "active",
  status_label: "进行中",
  is_active: true,
  writable: true,
  counts: { students: 0, submissions: 0, played: 0, classes: 8, covered_classes: 0 },
};

function makeConfig(inactiveClass8 = true): SongConfig {
  return {
    season: seasonSummary,
    writable: true,
    announcement: null,
    grades: [{
      id: 11,
      key: "g1",
      label: "高一",
      sort: 0,
      round_no: 1,
      active: true,
      classes: Array.from({ length: 8 }, (_, index) => ({
        id: index + 1,
        name: `${index + 1}班`,
        sort: index + 1,
        active: !(inactiveClass8 && index === 7),
      })),
    }],
    rule: null,
    ai: { configured: false, enabled: false, model: "" },
    inherited_from: null,
    previous_structure: null,
    can_undo: false,
  };
}

function gradeBlock(): HTMLElement {
  return screen.getByText("高一").closest(".song-grade-block") as HTMLElement;
}

async function renderManage(config: SongConfig) {
  vi.spyOn(api, "me").mockResolvedValue({
    user: { permissions: { can_manage_songrequest: true } },
  } as never);
  vi.spyOn(songApi, "adminSeasons").mockResolvedValue({
    active_id: 1,
    seasons: [seasonSummary],
  });
  vi.spyOn(songApi, "adminConfigTemplate").mockResolvedValue(config);
  vi.spyOn(songApi, "adminConfig").mockResolvedValue(config);
  render(<SongManagePage />);
  await screen.findByText("已勾选 7 个班");
}

describe("点歌配置：整年级关闭再开启", () => {
  afterEach(() => vi.restoreAllMocks());

  it("服务端已停用的班级不会被整年级重新勾选复活", async () => {
    const config = makeConfig(true);
    const save = vi.spyOn(songApi, "saveConfig").mockResolvedValue(config);
    await renderManage(config);

    fireEvent.click(within(gradeBlock()).getByRole("checkbox", { name: /高一/ }));
    await waitFor(() => expect(within(gradeBlock()).getByText("未启用")).toBeTruthy());
    fireEvent.click(within(gradeBlock()).getByRole("checkbox", { name: /高一/ }));
    await waitFor(() => expect(within(gradeBlock()).getByText("已勾选 7 个班")).toBeTruthy());
    expect((within(gradeBlock()).getByRole("checkbox", { name: "8班" }) as HTMLInputElement).checked)
      .toBe(false);

    fireEvent.click(screen.getByRole("button", { name: "保存配置" }));
    await waitFor(() => expect(save).toHaveBeenCalledTimes(1));
    const payload = save.mock.calls[0][0] as {
      grades: { classes: { name: string }[] }[];
    };
    expect(payload.grades[0].classes.map((item) => item.name)).toEqual([
      "1班", "2班", "3班", "4班", "5班", "6班", "7班",
    ]);
  });

  it("未保存时单独取消的班级，在整年级关闭再开启后仍保持取消", async () => {
    const config = makeConfig(false);
    vi.spyOn(songApi, "saveConfig").mockResolvedValue(config);
    vi.spyOn(api, "me").mockResolvedValue({
      user: { permissions: { can_manage_songrequest: true } },
    } as never);
    vi.spyOn(songApi, "adminSeasons").mockResolvedValue({
      active_id: 1,
      seasons: [seasonSummary],
    });
    vi.spyOn(songApi, "adminConfigTemplate").mockResolvedValue(config);
    vi.spyOn(songApi, "adminConfig").mockResolvedValue(config);
    render(<SongManagePage />);
    await screen.findByText("已勾选 8 个班");

    fireEvent.click(within(gradeBlock()).getByRole("checkbox", { name: "8班" }));
    await waitFor(() => expect(within(gradeBlock()).getByText("已勾选 7 个班")).toBeTruthy());
    fireEvent.click(within(gradeBlock()).getByRole("checkbox", { name: /高一/ }));
    await waitFor(() => expect(within(gradeBlock()).getByText("未启用")).toBeTruthy());
    fireEvent.click(within(gradeBlock()).getByRole("checkbox", { name: /高一/ }));
    await waitFor(() => expect(within(gradeBlock()).getByText("已勾选 7 个班")).toBeTruthy());
    expect((within(gradeBlock()).getByRole("checkbox", { name: "8班" }) as HTMLInputElement).checked)
      .toBe(false);
  });
});
