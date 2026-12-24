<Qucs Schematic 25.1.2>
<Properties>
  <View=0,0,1600,1000,1,0,0>
  <Grid=10,10,1>
</Properties>
<Symbol>
</Symbol>
<Components>
  <S4Q_V VDD 1 180 -290 20 -26 0 1 "DC 12" 1 "" 0 "" 0 "" 0 "" 0>
  <S4Q_V VG 1 40 90 20 -26 0 1 "PULSE(0 10 10u 100n 100n 40u 100u)" 1 "" 0 "" 0 "" 0 "" 0>
  <R R1 1 80 -160 20 -26 0 3 "100" 1 "26.85" 0 "0.0" 0 "0.0" 0 "26.85" 0 "european" 0>
  <Sub M1 1 60 -60 20 -26 0 0 "07_mosfet_switch_M1.sch" 0>
  <GND * 1 180 -240 20 -26 0 0>
  <GND * 1 40 140 20 -26 0 0>
  <GND * 1 80 -10 20 -26 0 0>
  <.TR TR1 1 0 250 20 -26 0 0 "lin" 1 "0" 1 "0.0003" 1 "3001" 1 "Trapezoidal" 0 "2" 0 "1 ns" 0 "1e-16" 0 "150" 0 "0.001" 0 "1 pA" 0 "1 uV" 0 "26.85" 0 "1e-3" 0 "1e-6" 0 "1" 0 "CroutLU" 0 "no" 0 "yes" 0 "0" 0>
  <INCLSCR INCLSCR1 1 0 350 20 -26 0 0 "\n.model NSW NMOS(LEVEL=1 VTO=2 KP=0.5)\n.meas tran off MAX V(drain)\n.meas tran on FIND V(drain) AT=30u" 1 "" 0 "" 0>
</Components>
<Wires>
  <180 -340 180 -320 "" 0 0 0 "">
  <180 -260 180 -240 "" 0 0 0 "">
  <40 120 40 140 "" 0 0 0 "">
  <80 -210 80 -190 "" 0 0 0 "">
  <80 -30 80 -10 "" 0 0 0 "">
  <80 -130 80 -90 "" 0 0 0 "">
  <40 -60 40 60 "" 0 0 0 "">
  <180 -340 180 -340 "vdd" 190 -370 0 "">
  <80 -210 80 -210 "vdd" 90 -240 0 "">
  <40 -60 40 -60 "gate" 50 -90 0 "">
  <80 -130 80 -130 "drain" 90 -160 0 "">
</Wires>
<Diagrams>
</Diagrams>
<Paintings>
  <Text 0 220 12 #000000 0 "Transistor as a switch: 12 V when off, and a few hundredths of a volt when on">
</Paintings>
