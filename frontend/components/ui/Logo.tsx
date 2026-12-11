import styles from "./Logo.module.css";

export function Logo() {
  return (
    <span className={styles.logo}>
      {/* biome-ignore lint/performance/noImgElement: small shared SVG brand asset, also used as the favicon */}
      <img src="/docintel.svg" width="32" height="32" alt="" />
      <span>DocIntel</span>
    </span>
  );
}
