import { beforeEach, describe, expect, it, vi } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter, useLocation } from "react-router-dom";
import MobileMePage from "../MobileMePage";

/**
 * 手机版「我的」：预演环境入口。
 *
 * 入口的显示条件与桌面页脚一致（/version/ 的 environment 字段），因此这里只需
 * 把 useBuildInfo 换成固定值，验证「正式站出现、预演站不出现」以及链接属性。
 */

const { buildInfo, meMock } = vi.hoisted(() => ({
  buildInfo: { value: null as { environment?: string } | null },
  meMock: vi.fn(),
}));

const verifiedMe = () => ({
  user: { id: 1, username: "u", permissions: {} },
  profile: { nickname: "U", is_verified: true },
  role: { label: "用户", variant: "user" },
});

vi.mock("../../api/client", () => ({
  api: {
    me: meMock,
    logout: vi.fn(() => Promise.resolve()),
  },
}));

vi.mock("../../components/LoginModalProvider", () => ({
  useLoginModal: () => ({ openLogin: vi.fn() }),
}));

vi.mock("../../components/MobileTabBar", () => ({ default: () => null }));

vi.mock("../../api/unreadBadges", () => ({
  useUnreadCounts: () => ({ signedIn: true, dm: 0, notif: 0 }),
  formatUnreadCount: (n: number) => String(n),
}));

vi.mock("../../theme", () => ({
  THEME_OPTIONS: [
    { value: "light", label: "浅色" },
    { value: "dark", label: "深色" },
    { value: "auto", label: "跟随系统" },
  ],
  useTheme: () => ({ pref: "auto", setPref: vi.fn() }),
}));

vi.mock("../../hooks/useBuildInfo", () => ({
  useBuildInfo: () => buildInfo.value,
}));

vi.mock("../../utils/device", () => ({
  isAppShell: () => false,
}));

const renderPage = () =>
  render(
    <MemoryRouter>
      <MobileMePage />
    </MemoryRouter>,
  );

describe("MobileMePage（我的）· 预演环境入口", () => {
  beforeEach(() => {
    buildInfo.value = null;
    meMock.mockReset();
    meMock.mockResolvedValue(verifiedMe());
  });

  it("正式站显示入口，新标签页打开并带 noopener", async () => {
    buildInfo.value = { environment: "production" };
    renderPage();

    const link = await screen.findByRole("link", { name: /测试环境/ });
    expect(link).toHaveAttribute("href", "https://8.153.145.175:52603/");
    expect(link).toHaveAttribute("target", "_blank");
    expect(link).toHaveAttribute("rel", "noopener noreferrer");
  });

  it("预演站里不显示（不自己链自己）", async () => {
    buildInfo.value = { environment: "test" };
    renderPage();

    await screen.findByText("个人资料");
    expect(screen.queryByRole("link", { name: /测试环境/ })).toBeNull();
  });

  it("环境未知（/version/ 未返回）时不显示，避免误报", async () => {
    buildInfo.value = null;
    renderPage();

    await screen.findByText("个人资料");
    expect(screen.queryByRole("link", { name: /测试环境/ })).toBeNull();
  });
});

describe("MobileMePage（我的）· 账号认证入口", () => {
  function LocationProbe() {
    const loc = useLocation();
    return <span data-testid="loc">{loc.pathname + loc.search}</span>;
  }

  beforeEach(() => {
    buildInfo.value = null;
    meMock.mockReset();
  });

  it("未认证用户显示「账号认证」入口，点击跳到 /profile?tab=verification", async () => {
    meMock.mockResolvedValue({
      user: { id: 1, username: "u", permissions: {} },
      profile: { nickname: "U", is_verified: false },
      role: { label: "访客", variant: "visitor" },
    });
    render(
      <MemoryRouter>
        <MobileMePage />
        <LocationProbe />
      </MemoryRouter>,
    );

    const entry = await screen.findByRole("link", { name: /账号认证/ });
    fireEvent.click(entry);
    await waitFor(() =>
      expect(screen.getByTestId("loc")).toHaveTextContent("/profile?tab=verification"),
    );
  });

  it("已认证用户不显示该入口", async () => {
    meMock.mockResolvedValue(verifiedMe());
    render(
      <MemoryRouter>
        <MobileMePage />
      </MemoryRouter>,
    );

    await screen.findByText("个人资料");
    expect(screen.queryByRole("link", { name: /账号认证/ })).toBeNull();
  });
});
