/** @type {import('tailwindcss').Config} */
module.exports = {
  content: [
    "./templates/**/*.html",
    "./apps/**/*.py",
    "./static/js/**/*.js",
  ],
  safelist: [
    {
      pattern: /^(bg|text|border)-(emerald|amber|red|blue|indigo|slate|yellow|orange|violet)-(50|100|200|500|600|700|800|900)$/,
    },
    "opacity-45",
  ],
  theme: {
    extend: {},
  },
  plugins: [],
};
