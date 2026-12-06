export default ({ router, isServer }) => {
  if (isServer) return;

  router.beforeEach((to, from, next) => {
    // vdoing 用 Vue Router 处理站内导航，众包工作台由 public 静态目录提供。
    if (to.path === '/crowd/') {
      window.location.assign(router.resolve(to.fullPath).href);
      return next(false);
    }
    next();
  });

  router.afterEach(() => {
    // 将已有广告关闭按钮的行为改为隐藏。
    setTimeout(() => {
      const ad = document.querySelector('.page-wwads');
      const closeButton = ad && ad.querySelector('.wwads-hide');
      if (closeButton) {
        closeButton.onclick = () => {
          ad.style.display = 'none';
        };
      }
    }, 900);
  });
};
