<Qucs Schematic 25.1.2>
<Properties>
  <View=0,0,1600,1000,1,0,0>
  <Grid=10,10,1>
</Properties>
<Symbol>
</Symbol>
<Components>
  <S4Q_V V1 1 40 90 20 -26 0 1 "SINE(0 0.1 1k)" 1 "" 0 "" 0 "" 0 "" 0>
  <R R1 1 70 20 20 -26 0 0 "1 k" 1 "26.85" 0 "0.0" 0 "0.0" 0 "26.85" 0 "european" 0>
  <R R2 1 170 20 20 -26 0 0 "10 k" 1 "26.85" 0 "0.0" 0 "0.0" 0 "26.85" 0 "european" 0>
  <Sub X1 1 180 -90 20 -26 0 0 "05_inverting_amplifier_X1.sch" 0>
  <GND * 1 40 140 20 -26 0 0>
  <GND * 1 80 -100 20 -26 0 0>
  <.TR TR1 1 0 250 20 -26 0 0 "lin" 1 "0" 1 "0.005" 1 "1001" 1 "Trapezoidal" 0 "2" 0 "1 ns" 0 "1e-16" 0 "150" 0 "0.001" 0 "1 pA" 0 "1 uV" 0 "26.85" 0 "1e-3" 0 "1e-6" 0 "1" 0 "CroutLU" 0 "no" 0 "yes" 0 "0" 0>
  <INCLSCR INCLSCR1 1 0 350 20 -26 0 0 "\n.meas tran swing PP V(out) FROM=2m TO=5m" 1 "" 0 "" 0>
  <INCLSCR INCLSCR2 1 0 295 20 -26 0 0 "\n.subckt OPA plus minus out\nE1 a 0 plus minus 100k\nR1 a b 1k\nC1 b 0 1.6u\nE2 out 0 b 0 1\n.ends" 1 "" 0 "" 0>
</Components>
<Wires>
  <40 120 40 140 "" 0 0 0 "">
  <80 -100 100 -100 "" 0 0 0 "">
  <40 20 40 60 "" 0 0 0 "">
  <100 20 140 20 "" 0 0 0 "">
  <100 -80 100 20 "" 0 0 0 "">
  <200 20 260 20 "" 0 0 0 "">
  <260 -100 260 20 "" 0 0 0 "">
  <40 20 40 20 "in" 50 -10 0 "">
  <100 -80 100 -80 "minus" 110 -110 0 "">
  <260 -100 260 -100 "out" 270 -130 0 "">
</Wires>
<Diagrams>
</Diagrams>
<Paintings>
  <Text 0 220 12 #000000 0 "Operational amplifier with a gain of -R2/R1 = -10">
</Paintings>
