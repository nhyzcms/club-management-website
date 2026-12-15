import { describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, Route, Routes } from "react-router-dom";

const { registerMock, memberIdentityMock } = vi.hoisted(() => ({
  registerMock: vi.fn(),
  memberIdentityMock: vi.fn(),
}));

vi.mock("../../api/client", () => ({
  api: { register: registerMock, memberIdentity: memberIdentityMock },
}));
vi.mock("../../api/sitePolicy", () => ({
  useSitePolicy: () => ({ registration_enabled: true }),
}));
vi.mock("../../components/AppShell", () => ({
  default: ({ children }: { children?: React.ReactNode }) => <div>{children}</div>,
}));
vi.mock("../../components/LoginModalProvider", () => ({
  useLoginModal: () => ({ openLogin: vi.fn(), notifyAuthChange: vi.fn() }),
}));
vi.mock("../../turnstile", () => ({
  useTurnstile: () => ({
    containerRef: { current: null },
    token: "",
    reset: vi.fn(),
    enabled: false,
    policyReady: true,
  }),
}));

import RegisterPage from "../RegisterPage";

function renderPage() {
  return render(
    <MemoryRouter initialEntries={["/register"]}>
      <RegisterPage />
    </MemoryRouter>,
  );
}

describe("RegisterPage（注册页）· 校牌号", () => {
  it("只有在校生 / 毕业生显示校牌号输入框", () => {
    renderPage();
    expect(screen.queryByLabelText("校牌号")).not.toBeInTheDocument();

    const select = screen.getByLabelText("身份");
    fireEvent.change(select, { target: { value: "student" } });
    expect(screen.getByLabelText("校牌号")).toBeInTheDocument();

    fireEvent.change(select, { target: { value: "graduate" } });
    expect(screen.getByLabelText("校牌号")).toBeInTheDocument();

    fireEvent.change(select, { target: { value: "teacher" } });
    expect(screen.queryByLabelText("校牌号")).not.toBeInTheDocument();
  });

  it("填了校牌号则随注册表单提交", async () => {
    registerMock.mockResolvedValueOnce({ logged_in: true });
    memberIdentityMock.mockResolvedValueOnce({ enabled: true, bound: null, candidates: [] });

    renderPage();
    fireEvent.change(screen.getByLabelText("用户名"), { target: { value: "newbie" } });
    fireEvent.change(screen.getByLabelText("密码"), { target: { value: "StrongPass123!" } });
    fireEvent.change(screen.getByLabelText("确认密码"), { target: { value: "StrongPass123!" } });
    fireEvent.change(screen.getByLabelText("真实姓名"), { target: { value: "张三" } });
    fireEvent.change(screen.getByLabelText("身份"), { target: { value: "student" } });
    fireEvent.change(screen.getByLabelText("校牌号"), { target: { value: " A001 " } });
    fireEvent.click(screen.getByRole("button", { name: "注册" }));

    await waitFor(() => expect(registerMock).toHaveBeenCalledTimes(1));
    const fd = registerMock.mock.calls[0][0] as FormData;
    expect(fd.get("card_no")).toBe("A001");
    expect(fd.get("identity")).toBe("student");
  });
});

describe("RegisterPage（注册页）· 教师部门", () => {
  it("只有教师显示部门下拉框，切走时清空已选部门", () => {
    renderPage();
    expect(screen.queryByLabelText("所属部门")).not.toBeInTheDocument();

    const select = screen.getByLabelText("身份");
    fireEvent.change(select, { target: { value: "teacher" } });
    const dept = screen.getByLabelText("所属部门");
    expect(dept).toBeInTheDocument();

    // 选了德育处再切回学生：下拉消失；再切回教师：已选值被清空
    fireEvent.change(dept, { target: { value: "moral" } });
    fireEvent.change(select, { target: { value: "student" } });
    expect(screen.queryByLabelText("所属部门")).not.toBeInTheDocument();
    fireEvent.change(select, { target: { value: "teacher" } });
    expect((screen.getByLabelText("所属部门") as HTMLSelectElement).value).toBe("");
  });

  it("教师选了部门则随注册表单提交", async () => {
    registerMock.mockResolvedValueOnce({ logged_in: true });
    memberIdentityMock.mockResolvedValueOnce({ enabled: true, bound: null, candidates: [] });

    renderPage();
    fireEvent.change(screen.getByLabelText("用户名"), { target: { value: "teacher1" } });
    fireEvent.change(screen.getByLabelText("密码"), { target: { value: "StrongPass123!" } });
    fireEvent.change(screen.getByLabelText("确认密码"), { target: { value: "StrongPass123!" } });
    fireEvent.change(screen.getByLabelText("真实姓名"), { target: { value: "李老师" } });
    fireEvent.change(screen.getByLabelText("身份"), { target: { value: "teacher" } });
    fireEvent.change(screen.getByLabelText("所属部门"), { target: { value: "sports" } });
    fireEvent.click(screen.getByRole("button", { name: "注册" }));

    await waitFor(() => expect(registerMock).toHaveBeenCalledTimes(1));
    const fd = registerMock.mock.calls[0][0] as FormData;
    expect(fd.get("identity")).toBe("teacher");
    expect(fd.get("department")).toBe("sports");
  });

  it("教师不选部门也能注册（非必填，不携带该字段）", async () => {
    registerMock.mockResolvedValueOnce({ logged_in: true });
    memberIdentityMock.mockResolvedValueOnce({ enabled: true, bound: null, candidates: [] });

    renderPage();
    fireEvent.change(screen.getByLabelText("用户名"), { target: { value: "teacher2" } });
    fireEvent.change(screen.getByLabelText("密码"), { target: { value: "StrongPass123!" } });
    fireEvent.change(screen.getByLabelText("确认密码"), { target: { value: "StrongPass123!" } });
    fireEvent.change(screen.getByLabelText("真实姓名"), { target: { value: "王老师" } });
    fireEvent.change(screen.getByLabelText("身份"), { target: { value: "teacher" } });
    fireEvent.click(screen.getByRole("button", { name: "注册" }));

    await waitFor(() => expect(registerMock).toHaveBeenCalledTimes(1));
    const fd = registerMock.mock.calls[0][0] as FormData;
    expect(fd.get("department")).toBeNull();
  });
});

describe("RegisterPage（注册页）· 注册成功后的认证引导", () => {
  function renderWithRoutes() {
    return render(
      <MemoryRouter initialEntries={["/register"]}>
        <Routes>
          <Route path="/register" element={<RegisterPage />} />
          <Route path="/profile" element={<div>PROFILE_ROUTE</div>} />
          <Route path="/" element={<div>HOME_ROUTE</div>} />
        </Routes>
      </MemoryRouter>,
    );
  }

  async function submitRegister() {
    fireEvent.change(screen.getByLabelText("用户名"), { target: { value: "newbie2" } });
    fireEvent.change(screen.getByLabelText("密码"), { target: { value: "StrongPass123!" } });
    fireEvent.change(screen.getByLabelText("确认密码"), { target: { value: "StrongPass123!" } });
    fireEvent.change(screen.getByLabelText("真实姓名"), { target: { value: "李四" } });
    fireEvent.change(screen.getByLabelText("身份"), { target: { value: "student" } });
    fireEvent.click(screen.getByRole("button", { name: "注册" }));
  }

  it("成功页显示「去完成身份认证」，点击跳到 /profile?tab=verification", async () => {
    registerMock.mockResolvedValueOnce({ logged_in: true });
    memberIdentityMock.mockResolvedValueOnce({ enabled: false, bound: null, candidates: [] });
    renderWithRoutes();

    await submitRegister();
    const btn = await screen.findByRole("button", { name: "去完成身份认证" });
    fireEvent.click(btn);

    await waitFor(() => expect(screen.getByText("PROFILE_ROUTE")).toBeInTheDocument());
  });

  it("保留「先进入首页」按钮，点击回首页", async () => {
    registerMock.mockResolvedValueOnce({ logged_in: true });
    memberIdentityMock.mockResolvedValueOnce({ enabled: false, bound: null, candidates: [] });
    renderWithRoutes();

    await submitRegister();
    const btn = await screen.findByRole("button", { name: "先进入首页" });
    fireEvent.click(btn);

    await waitFor(() => expect(screen.getByText("HOME_ROUTE")).toBeInTheDocument());
  });
});
