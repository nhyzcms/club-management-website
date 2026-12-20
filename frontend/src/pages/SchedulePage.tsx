import { useNavigate } from "react-router-dom";
import AppShell from "../components/AppShell";
import MobilePage from "../components/MobilePage";
import { isMobileDevice } from "../utils/device";

/** 各年级课程表文件（/file/<年级前缀><班级号>.yml）。 */
const GRADES = [
  { label: "高一年级", prefix: "高一" },
  { label: "高二年级", prefix: "高二" },
  { label: "高三年级", prefix: "高三" },
];
const CLASS_NUMS = [1, 2, 3, 4, 5, 6, 7, 8];

export default function SchedulePage() {
  const navigate = useNavigate();

  if (isMobileDevice()) {
    return (
      <MobilePage title="课表下载" back="/m/me">
        <div className="mw-section" style={{ marginTop: 0 }}>
          <h2>ClassIsland</h2>
          <div className="m-dl-list">
            <a className="m-dl-row" href="/file/ClassIsland快速使用指南.pdf" download>
              ClassIsland 快速使用指南（PDF）<span className="m-dl-arrow">下载</span>
            </a>
            <a className="m-dl-row" href="/file/ClassIsland.zip" download>
              ClassIsland 压缩包<span className="m-dl-arrow">下载</span>
            </a>
          </div>
        </div>

        {GRADES.map((g) => (
          <div key={g.label} className="mw-section">
            <h2>{g.label}</h2>
            <div className="m-dl-list">
              {CLASS_NUMS.map((n) => (
                <a key={n} className="m-dl-row" href={`/file/${g.prefix}${n}.yml`} download>
                  {g.prefix}
                  {n}班课程表<span className="m-dl-arrow">下载</span>
                </a>
              ))}
            </div>
          </div>
        ))}
      </MobilePage>
    );
  }

  return (
    <AppShell>
      {/* 顶部头部 */}
      <div className="page-head">
        <div className="container">
          <nav className="breadcrumb">
            <a
              href="#"
              onClick={(e) => {
                e.preventDefault();
                navigate("/");
              }}
            >
              主页
            </a>
            <span className="sep">/</span>
            <span>课表下载</span>
          </nav>
          <div className="page-head-row">
            <div>
              <h1>课表下载</h1>
              <p className="section-sub">ClassIsland 及各班级课程表文件下载。</p>
            </div>
          </div>
        </div>
      </div>

      {/* 页面核心 */}
      <div className="container" style={{ paddingTop: 24, paddingBottom: 40 }}>
        <div style={{ backgroundColor: "var(--card-bg, #fff)", padding: "24px 32px", borderRadius: "8px" }}>
          <a href="/file/ClassIsland快速使用指南.pdf" download>
            <p>点击下载ClassIsland快速使用指南</p>
          </a>
          <h1>ClassIsland压缩包下载</h1>
          <a href="/file/ClassIsland.zip" download>
            <p>点击下载ClassIsland压缩包</p>
          </a>

          <h1>各班课程表文件下载</h1>

          {GRADES.map((g) => (
            <div key={g.label}>
              <h2>{g.label}</h2>
              {CLASS_NUMS.map((n) => (
                <a key={n} href={`/file/${g.prefix}${n}.yml`} download>
                  <p>
                    点击下载{g.prefix}
                    {n}班课程表文件
                  </p>
                </a>
              ))}
            </div>
          ))}
        </div>
      </div>
    </AppShell>
  );
}
