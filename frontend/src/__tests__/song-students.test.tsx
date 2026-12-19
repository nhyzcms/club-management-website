import { afterEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { songApi, type SongGradeOption, type SongStudentPage } from "../api/song";
import StudentsTab from "../components/song/admin/StudentsTab";

const grades: SongGradeOption[] = [
  {
    id: 1, key: "g6", label: "六年级", sort: 0, round_no: 0, active: true,
    classes: [{ id: 1, name: "1班", sort: 1, active: true }, { id: 2, name: "2班", sort: 2, active: true }],
  },
];

const page: SongStudentPage = {
  season: {
    id: 1, name: "2026-2027 第一学期", start_date: "2026-09-01", end_date: "2027-01-20",
    run_weekdays: [1, 2, 3, 4, 5], status: "active", status_label: "进行中",
  },
  total: 1, page: 1, page_size: 30,
  results: [{
    id: 7, real_name: "甲", grade: "六年级", grade_key: "g6", class_name: "1班",
    class_locked: true, submit_count: 0, success_count: 0, submission_count: 0,
  }],
};

describe("点歌管理台学生名单", () => {
  afterEach(() => vi.restoreAllMocks());

  it("列出未投稿学生并可更正班级", async () => {
    const students = vi.spyOn(songApi, "students").mockResolvedValue(page);
    const save = vi.spyOn(songApi, "studentProfile").mockResolvedValue({ student: {} });
    render(<StudentsTab seasonId={1} grades={grades} onError={vi.fn()} onNotice={vi.fn()} />);

    expect(await screen.findByText("甲")).toBeTruthy();
    expect(students).toHaveBeenCalledWith(expect.objectContaining({ season: 1, page: 1 }));
    expect(screen.getByText("已锁定")).toBeTruthy();
    expect(screen.getByText("未投稿的已登记学生也可在此更正姓名 / 年级 / 班级")).toBeTruthy();

    fireEvent.click(screen.getByRole("button", { name: "更正资料" }));
    // 弹窗里的班级下拉改到 2班
    const selects = screen.getAllByRole("combobox") as HTMLSelectElement[];
    const classSelectEl = selects[selects.length - 1];
    fireEvent.change(classSelectEl, { target: { value: "2班" } });
    fireEvent.click(screen.getByRole("button", { name: "保存" }));

    await waitFor(() => expect(save).toHaveBeenCalledTimes(1));
    expect(save).toHaveBeenCalledWith(7, expect.objectContaining({
      real_name: "甲", grade_key: "g6", class_name: "2班", unlock: false,
    }));
  });
});
