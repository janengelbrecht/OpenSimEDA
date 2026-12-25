<Qucs Schematic 25.1.2>
<Properties>
  <View=0,0,1600,1000,1,0,0>
  <Grid=10,10,1>
</Properties>
<Symbol>
</Symbol>
<Components>
  <S4Q_V V1 1 50 100 20 -26 0 2 "SINE(0 12 50)" 1 "" 0 "" 0 "" 0 "" 0>
  <Sub D1 1 50 0 20 -26 0 1 "03_bridge_rectifier_D1.sch" 0>
  <Sub D2 1 150 0 20 -26 0 1 "03_bridge_rectifier_D1.sch" 0>
  <Sub D3 1 20 190 20 -26 0 2 "03_bridge_rectifier_D1.sch" 0>
  <Sub D4 1 160 130 20 -26 0 2 "03_bridge_rectifier_D1.sch" 0>
  <C C1 1 240 30 20 -26 0 3 "470 u" 1 "" 0 "neutral" 0>
  <R R1 1 340 30 20 -26 0 3 "470" 1 "26.85" 0 "0.0" 0 "0.0" 0 "26.85" 0 "european" 0>
  <GND * 1 20 240 20 -26 0 0>
  <GND * 1 160 180 20 -26 0 0>
  <GND * 1 240 80 20 -26 0 0>
  <GND * 1 340 80 20 -26 0 0>
  <.TR TR1 1 0 350 20 -26 0 0 "lin" 1 "0" 1 "0.2" 1 "4001" 1 "Trapezoidal" 0 "2" 0 "1 ns" 0 "1e-16" 0 "150" 0 "0.001" 0 "1 pA" 0 "1 uV" 0 "26.85" 0 "1e-3" 0 "1e-6" 0 "1" 0 "CroutLU" 0 "no" 0 "yes" 0 "0" 0>
  <INCLSCR INCLSCR1 1 0 450 20 -26 0 0 "\n.model DR D(IS=1e-9 N=1.8 RS=0.05 CJO=50p)\n.meas tran average AVG V(out) FROM=100m TO=200m\n.meas tran ripple PP V(out) FROM=100m TO=200m" 1 "" 0 "" 0>
</Components>
<Wires>
  <20 220 20 240 "" 0 0 0 "">
  <160 160 160 180 "" 0 0 0 "">
  <240 60 240 80 "" 0 0 0 "">
  <340 60 340 80 "" 0 0 0 "">
  <0 100 20 100 "" 0 0 0 "">
  <0 100 0 160 "" 0 0 0 "">
  <0 160 20 160 "" 0 0 0 "">
  <180 0 240 0 "" 0 0 0 "">
  <80 100 120 100 "" 0 0 0 "">
  <120 100 160 100 "" 0 0 0 "">
  <20 0 20 100 "" 0 0 0 "">
  <80 0 80 30 "" 0 0 0 "">
  <80 30 180 30 "" 0 0 0 "">
  <180 0 180 30 "" 0 0 0 "">
  <240 0 340 0 "" 0 0 0 "">
  <80 100 120 100 "" 0 0 0 "">
  <120 0 120 100 "" 0 0 0 "">
  <20 160 20 160 "a" 30 130 0 "">
  <160 100 160 100 "b" 170 70 0 "">
  <340 0 340 0 "out" 350 -30 0 "">
</Wires>
<Diagrams>
</Diagrams>
<Paintings>
  <Text 0 320 12 #000000 0 "Bridge rectifier with smoothing: the peak less two diodes, and a little ripple">
</Paintings>
