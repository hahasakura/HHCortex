import React from "react";
import "./home-logo.css";

const logoPaths = [
  {
    fill: "var(--brand-mark-1, #1946bd)",
    d: "M1 14A15 15 0 0 1 14 1V6A10 10 0 0 0 6 14Z M31 18A15 15 0 0 1 18 31V26A10 10 0 0 0 26 18Z M7 15H11L14 9L18 18L20 15H25V18H22L18 24L14 16L13 18H7Z",
  },
  {
    fill: "var(--brand-mark-2, #3478ff)",
    d: "M18 1A15 15 0 0 1 31 14H26A10 10 0 0 0 18 6Z M1 18H6A10 10 0 0 0 14 26V31A15 15 0 0 1 1 18Z",
  },
];

export default function HomeLogo() {
  return (
    <div className="home-logo" aria-hidden="true">
      <svg
        className="home-logo-glyph"
        viewBox="0 0 32 32"
        width="64"
        height="64"
        fillRule="evenodd"
        focusable="false"
      >
        {logoPaths.map((path) => (
          <path key={path.fill} fill={path.fill} d={path.d} />
        ))}
      </svg>
    </div>
  );
}
