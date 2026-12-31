import { afterEach, beforeEach, expect, it, vi } from "vitest";
import { act, fireEvent, render, screen } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { api } from "../../api/client";
import LoginModalProvider, { useLoginModal } from "../LoginModalProvider";
import ProfileCompletionHost from "../ProfileCompletionHost";
import SessionGuard from "../SessionGuard";

vi.mock("../../api/client", () => ({ api: { me: vi.fn() } }));
vi.mock("../LoginModal", () => ({ default: () => null }));
vi.mock("../../api/unreadBadges", () => ({ resetUnreadCounts: vi.fn() }));

const me = vi.mocked(api.me);
const session = { user: { id: 1 }, profile: { real_name: "成员" } };

function ChangeSession() {
  const { notifyAuthChange, loadSession } = useLoginModal();
  return <>
    <button onClick={notifyAuthChange}>切换会话</button>
    <button onClick={() => void loadSession().catch(() => {})}>读取会话</button>
  </>;
}

function mount() {
  return render(
    <MemoryRouter>
      <LoginModalProvider>
        <SessionGuard><ChangeSession /></SessionGuard>
        <ProfileCompletionHost />
      </LoginModalProvider>
    </MemoryRouter>,
  );
}

function visibility(hidden: boolean) {
  vi.spyOn(document, "hidden", "get").mockReturnValue(hidden);
  document.dispatchEvent(new Event("visibilitychange"));
}

async function tick(ms = 0) {
  await act(async () => { await vi.advanceTimersByTimeAsync(ms); });
}

beforeEach(() => {
  vi.useFakeTimers();
  me.mockReset().mockResolvedValue(session);
});

afterEach(() => { vi.useRealTimers(); });

it("首次检查与资料提醒共用请求，后台暂停，回来立即检查并恢复单个心跳", async () => {
  const view = mount();
  await tick();
  expect(me).toHaveBeenCalledTimes(1);
  await tick(15000);
  expect(me).toHaveBeenCalledTimes(2);
  visibility(true);
  await tick(60000);
  expect(me).toHaveBeenCalledTimes(2);
  visibility(false);
  expect(me).toHaveBeenCalledTimes(3);
  await tick(15000);
  expect(me).toHaveBeenCalledTimes(4);
  view.unmount();
  visibility(false);
  await tick(30000);
  expect(me).toHaveBeenCalledTimes(4);
});

it("切换会话不复用旧请求，旧响应不能为匿名用户启动心跳", async () => {
  let finish!: (value: typeof session) => void;
  me.mockReturnValueOnce(new Promise(resolve => { finish = resolve; }))
    .mockRejectedValueOnce({ status: 401 });
  mount();
  fireEvent.click(screen.getByText("切换会话"));
  expect(me).toHaveBeenCalledTimes(2);
  finish(session);
  await tick(30000);
  visibility(true);
  visibility(false);
  expect(me).toHaveBeenCalledTimes(2);
});

it("心跳遇到网络错误会重试，401 后停止，切回前台也不重启", async () => {
  me.mockResolvedValueOnce(session).mockRejectedValueOnce({ status: 0 })
    .mockRejectedValueOnce({ status: 401 });
  mount();
  await tick(60000);
  visibility(true);
  visibility(false);
  expect(me).toHaveBeenCalledTimes(3);
});

it("匿名提示只短时复用 401，登录后立即检查新会话", async () => {
  me.mockRejectedValue({ status: 401 });
  mount();
  await tick();
  fireEvent.click(screen.getByText("读取会话"));
  expect(me).toHaveBeenCalledTimes(1);
  await tick(5000);
  fireEvent.click(screen.getByText("读取会话"));
  await tick();
  expect(me).toHaveBeenCalledTimes(2);
  me.mockResolvedValue(session);
  fireEvent.click(screen.getByText("切换会话"));
  await tick();
  expect(me).toHaveBeenCalledTimes(3);
});
