create table Sample (
  n int unique,
  whole int optional,
  price decimal(2) optional,
  rate float optional,
  word text optional,
  raw bytes optional,
  step enum('low', 'mid', 'high', 'top') optional,
  day date optional,
  clock time optional,
  moment timestamp optional
);
