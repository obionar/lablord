// Narrow the second selector before htmx serializes the filter form.
(() => {
  const form = document.querySelector(".device-filters");
  const kinds = JSON.parse(form.dataset.branches);
  const {device_type: type, brand} = form.elements;
  function updateBrands() {
    const selected = brand.value;
    const names = kinds[type.value];
    brand.replaceChildren(new Option("All brands", ""), ...names.map(name => new Option(name, name)));
    if (names.includes(selected)) brand.value = selected;
  }
  type.addEventListener("change", updateBrands, true);
  updateBrands();
})();
